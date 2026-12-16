"""Static and pure-logic checks for examples/projects/* (no Docker, GPU, Ollama or control plane needed).

- every .py compiles
- every fereld.yaml passes control_plane.manifest.parse_manifest/plan_manifest and names
  templates/engines the reconciler supports
- every `fereld ...` command in the READMEs exists in the real CLI parser (subcommands and flags)
- every SDK attribute the scripts use exists in this checkout's sdk/fereld
- each README has the required sections
- the examples' pure logic (RAG chunking/retrieval, SQL calls, batch math, device selection)
"""
import ast
import datetime
import importlib.util
import json
import os
import py_compile
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PROJECTS = ROOT / "examples" / "projects"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

REQUIRED_SECTIONS = (
    "Prerequisites", "Resource requirements", "Commands", "Expected output",
    "Verification", "Troubleshooting", "Cleanup", "Known limitations",
)
PROJECT_DIRS = sorted(p for p in PROJECTS.iterdir() if p.is_dir() and not p.name.startswith(("_", ".")))
SUPPORTED_ENGINES = {"ollama", "vllm", "sglang", "llama_cpp"}  # InferenceEngineAdapter.probe_engines keys


def _load(rel_path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, PROJECTS / rel_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------- SDK attribute discovery (AST)

def _chain(node):
    """For a.b.c returns ('a', ['b', 'c']); descends through calls so fereld.Image.x().y -> ('fereld', ['Image', 'x', 'y'])."""
    parts = []
    while True:
        if isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        elif isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, ast.Name):
            return node.id, list(reversed(parts))
        else:
            return None, []


def sdk_uses(source: str, label: str) -> list:
    """Returns [{file, kind, chain}] for every attribute the code takes from the Fereld SDK."""
    tree = ast.parse(source)
    app_vars, remote_fns, call_vars = set(), set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            root, parts = _chain(node.value.func)
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if root == "fereld" and parts == ["App"]:
                app_vars.update(names)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            for dec in node.decorator_list:
                root, _ = _chain(dec)
                if root in app_vars:
                    remote_fns.add(node.name)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            root, parts = _chain(node.value.func)
            if root in remote_fns and parts and parts[-1] == "spawn":
                call_vars.update(t.id for t in node.targets if isinstance(t, ast.Name))

    uses, seen = [], set()

    def add(kind, chain):
        key = (kind, tuple(chain))
        if key not in seen:
            seen.add(key)
            uses.append({"file": label, "kind": kind, "chain": list(chain)})

    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        if isinstance(node.value, ast.Name):
            name = node.value.id
            if name == "fereld":
                add("module", [node.attr])
            elif name in app_vars:
                add("app", [node.attr])
            elif name in remote_fns:
                add("remote_fn", [node.attr])
            elif name in call_vars:
                add("function_call", [node.attr])
        elif isinstance(node.value, ast.Call):
            root, parts = _chain(node.value)
            if root == "fereld" and parts[:1] == ["Image"]:
                add("image", [node.attr])
        elif isinstance(node.value, ast.Attribute):
            root, parts = _chain(node)
            if root == "fereld":
                add("module", parts)
    return uses


# Runs in a subprocess with this checkout's sdk first on PYTHONPATH, so a fereld package installed
# elsewhere in the virtualenv (or already imported by another test) cannot mask a missing attribute.
_PROBE = r'''
import argparse, json, sys
import fereld
from fereld import cli
from fereld.function import RemoteFunction, FunctionCall

assert fereld.__file__.startswith(sys.argv[1]), fereld.__file__

class _Stop(Exception):
    pass

captured = {}
_orig = argparse.ArgumentParser.parse_known_args
def _capture(self, *args, **kwargs):
    if self.prog == "fereld":
        captured["parser"] = self
        raise _Stop()
    return _orig(self, *args, **kwargs)
argparse.ArgumentParser.parse_known_args = _capture
sys.argv = ["fereld"]
try:
    cli.main()
except _Stop:
    pass

def describe(parser):
    node = {"options": [], "subcommands": {}}
    for action in parser._actions:
        node["options"].extend(action.option_strings)
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                node["subcommands"][name] = describe(sub)
    return node

targets = {
    "module": fereld,
    "app": fereld.App,
    "remote_fn": RemoteFunction,
    "image": fereld.Image,
    "function_call": FunctionCall(task_id="probe"),
}
missing = []
for use in json.load(sys.stdin):
    obj = targets[use["kind"]]
    for part in use["chain"]:
        if not hasattr(obj, part):
            missing.append(use)
            break
        obj = getattr(obj, part)
print(json.dumps({"cli": describe(captured["parser"]), "missing": missing}))
'''

# The calls the previous versions of these examples made; the checker must flag them.
_KNOWN_BAD = """
import fereld
app = fereld.App("x")
@app.function()
def f(x): return x
app.map(f, [1])
app.run_remote(f)
@fereld.web_endpoint(method="GET")
def g(): pass
"""


def _example_sources():
    return sorted(PROJECTS.rglob("*.py"))


def _probe():
    uses = []
    for path in _example_sources():
        uses.extend(sdk_uses(path.read_text(encoding="utf-8"), str(path.relative_to(PROJECTS))))
    uses.extend(sdk_uses(_KNOWN_BAD, "<known-bad>"))
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(ROOT / "sdk"), str(ROOT)]))
    env.pop("FERELD_API_KEY", None)
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE, str(ROOT / "sdk")],
        input=json.dumps(uses), capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"SDK probe failed:\n{proc.stderr}")
    return uses, json.loads(proc.stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------- README command extraction

_CMD_RE = re.compile(r"(?:^|[\s;&|(`])fereld\s+([^\n`#|;&)]*)")


def readme_commands(text: str) -> list:
    """Returns the token lists of every `fereld <...>` invocation inside code blocks or code spans."""
    code = re.findall(r"```[^\n]*\n(.*?)```", text, flags=re.S)
    prose = re.sub(r"```.*?```", "", text, flags=re.S)
    code += re.findall(r"`([^`\n]+)`", prose)
    commands = []
    for snippet in code:
        for match in _CMD_RE.finditer(snippet):
            tokens = match.group(1).split()
            if tokens:
                commands.append(tokens)
    return commands


def check_command(tree: dict, tokens: list):
    """Returns an error string, or None if the CLI parser accepts these subcommands and flags."""
    node, path = tree, ["fereld"]
    for tok in tokens:
        if tok.startswith("-"):
            flag = tok.split("=", 1)[0]
            if flag not in node["options"]:
                return f"{' '.join(path)}: unknown option {flag}"
        elif node["subcommands"]:
            if tok not in node["subcommands"]:
                return f"{' '.join(path)}: unknown subcommand {tok!r}"
            node = node["subcommands"][tok]
            path.append(tok)
        # anything else is a positional argument
    if node["subcommands"]:
        return f"{' '.join(path)}: missing subcommand"
    return None


class ExampleProjectStaticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.uses, probe = _probe()
        cls.cli_tree = probe["cli"]
        cls.missing = probe["missing"]

    def test_five_projects_with_readmes(self):
        self.assertEqual(len(PROJECT_DIRS), 5)
        for d in PROJECT_DIRS:
            self.assertTrue((d / "README.md").is_file(), d.name)

    def test_every_python_file_compiles(self):
        sources = _example_sources()
        self.assertGreaterEqual(len(sources), 5)
        with tempfile.TemporaryDirectory() as tmp:
            for path in sources:
                with self.subTest(path=path.name):
                    py_compile.compile(str(path), cfile=os.path.join(tmp, "x.pyc"), doraise=True)

    def test_every_manifest_parses_plans_and_uses_supported_runtimes(self):
        from control_plane.hosting import SERVICE_TEMPLATES
        from control_plane.manifest import parse_manifest, plan_manifest

        manifests = sorted(PROJECTS.rglob("fereld.yaml"))
        self.assertEqual([m.parent.name for m in manifests],
                         ["01_private_chat", "02_fastapi_postgres", "04_private_rag"])
        for path in manifests:
            with self.subTest(manifest=path.parent.name):
                parsed = parse_manifest(path.read_text(encoding="utf-8"))
                plan = plan_manifest(parsed)
                self.assertEqual(set(plan["order"]), set(parsed["services"]))
                for action in plan["actions"]:
                    if action["kind"] == "managed_service":
                        self.assertIn(action["template"], SERVICE_TEMPLATES)
                    elif action["kind"] == "inference":
                        self.assertIn(action["engine"].replace("-", "_"), SUPPORTED_ENGINES)
                        self.assertTrue(action.get("model"))
                    else:  # reconcile_manifest refuses app services without an explicit image
                        self.assertTrue(action.get("image"), action)

    def test_private_chat_plan_starts_inference_before_webui(self):
        from control_plane.manifest import parse_manifest, plan_manifest

        plan = plan_manifest(parse_manifest((PROJECTS / "01_private_chat" / "fereld.yaml").read_text()))
        self.assertEqual(plan["order"], ["inference", "webui"])

    def test_readmes_have_required_sections(self):
        for d in PROJECT_DIRS:
            headings = re.findall(r"^##\s+(.+?)\s*$", (d / "README.md").read_text(encoding="utf-8"), flags=re.M)
            for section in REQUIRED_SECTIONS:
                with self.subTest(project=d.name, section=section):
                    self.assertIn(section, headings)

    def test_gpu_readme_states_it_has_not_run_on_nvidia(self):
        text = (PROJECTS / "05_gpu_inference_api" / "README.md").read_text(encoding="utf-8")
        self.assertIn("has NOT yet been run on an NVIDIA GPU", text)

    def test_readme_fereld_commands_exist_in_cli(self):
        total = 0
        for readme in [PROJECTS / "README.md"] + [d / "README.md" for d in PROJECT_DIRS]:
            commands = readme_commands(readme.read_text(encoding="utf-8"))
            total += len(commands)
            for tokens in commands:
                with self.subTest(readme=readme.parent.name, command=" ".join(tokens)):
                    self.assertIsNone(check_command(self.cli_tree, tokens))
        self.assertGreaterEqual(total, 15)

    def test_command_checker_rejects_unregistered_commands(self):
        self.assertIsNotNone(check_command(self.cli_tree, ["manifest", "plan", "fereld.yaml"]))
        self.assertIsNotNone(check_command(self.cli_tree, ["secret", "rotate", "x"]))
        self.assertIsNotNone(check_command(self.cli_tree, ["deploy", "fereld.yaml", "--force"]))
        self.assertIsNone(check_command(self.cli_tree, ["deploy", "fereld.yaml", "--dry-run"]))
        self.assertIsNone(check_command(self.cli_tree, ["worker", "join", "--server", "u", "--token", "t"]))

    def test_readme_script_paths_exist(self):
        for d in PROJECT_DIRS:
            text = (d / "README.md").read_text(encoding="utf-8")
            for rel in re.findall(r"examples/projects/[\w./-]+\.(?:py|yaml)", text):
                with self.subTest(project=d.name, path=rel):
                    self.assertTrue((ROOT / rel).is_file())

    def test_examples_use_only_existing_sdk_attributes(self):
        example_missing = [m for m in self.missing if m["file"] != "<known-bad>"]
        self.assertEqual(example_missing, [])
        self.assertTrue(any(u["kind"] == "remote_fn" for u in self.uses if u["file"] != "<known-bad>"))

    def test_sdk_checker_flags_removed_apis(self):
        flagged = {(m["kind"], m["chain"][0]) for m in self.missing if m["file"] == "<known-bad>"}
        self.assertEqual(flagged, {("app", "map"), ("app", "run_remote"), ("module", "web_endpoint")})


# ---------------------------------------------------------------- pure logic

class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.executed.append((" ".join(sql.split()), params))

    def fetchone(self):
        return self.conn.rows[0]

    def fetchall(self):
        return list(self.conn.rows)


class _FakeConn:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.executed = []
        self.commits = 0

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.commits += 1


class FastApiPostgresLogicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ex = _load("02_fastapi_postgres/app.py", "example_02_app")

    def test_database_dsn_prefers_url_then_libpq_env(self):
        self.assertEqual(self.ex.database_dsn({"DATABASE_URL": " postgresql://u:p@h/db "}), "postgresql://u:p@h/db")
        self.assertEqual(self.ex.database_dsn({"PGHOST": "db.internal"}), "")
        with self.assertRaises(RuntimeError):
            self.ex.database_dsn({})

    def test_insert_select_and_schema_issue_real_sql(self):
        now = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)
        conn = _FakeConn(rows=[(7, "hi", now)])
        self.ex.ensure_schema(conn)
        note = self.ex.insert_note(conn, "  hi  ")
        notes = self.ex.list_notes(conn, 5000)
        self.assertEqual(note, {"id": 7, "body": "hi", "created_at": now.isoformat()})
        self.assertEqual(notes, [note])
        sqls = [s for s, _ in conn.executed]
        self.assertTrue(sqls[0].startswith("CREATE TABLE IF NOT EXISTS fereld_notes"))
        self.assertEqual(conn.executed[1], (" ".join(self.ex.INSERT_SQL.split()), ("hi",)))
        self.assertEqual(conn.executed[2][1], (100,))  # limit clamped
        self.assertEqual(conn.commits, 2)

    def test_insert_rejects_blank_and_oversized_bodies(self):
        for body in ("", "   ", "x" * 2001):
            with self.assertRaises(ValueError):
                self.ex.insert_note(_FakeConn(), body)

    def test_functions_request_secret_and_forwarded_port(self):
        self.assertEqual(self.ex.serve.ports, [self.ex.API_PORT])
        self.assertEqual(self.ex.roundtrip.secrets[0].name, "fastapi-postgres-db")
        self.assertIn("psycopg[binary]>=3.1,<4", self.ex.image.pip_packages)


class BatchLogicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ex = _load("03_python_batch_processing/batch.py", "example_03_batch")

    def test_closed_form_matches_brute_force(self):
        for start, stop in [(0, 0), (0, 1), (0, 10), (5, 17), (100, 1000), (999, 1000)]:
            self.assertEqual(self.ex.sum_of_squares_closed_form(start, stop), sum(i * i for i in range(start, stop)))

    def test_chunk_results_verify(self):
        good = [self.ex.process_chunk.fn(i, 1000) for i in range(3)]
        self.assertEqual(self.ex.verify(good, 1000), [])
        self.assertEqual(good[1]["start"], 1000)
        bad = dict(good[2], sum_of_squares=good[2]["sum_of_squares"] + 1)
        self.assertEqual(self.ex.verify(good[:2] + [bad], 1000), [2])
        with self.assertRaises(ValueError):
            self.ex.chunk_bounds(-1, 10)


class RagLogicTests(unittest.TestCase):
    VOCAB = ["vacation", "days", "employees", "receipts", "expense", "on-call", "pages", "laptops", "encryption"]

    @classmethod
    def setUpClass(cls):
        cls.ex = _load("04_private_rag/rag.py", "example_04_rag")

    def fake_embed(self, texts):
        out = []
        for text in texts:
            words = [w.strip(".,;:?!").lower() for w in text.split()]
            out.append([float(sum(1 for w in words if w.startswith(v))) for v in self.VOCAB])
        return out

    def test_chunk_text_windows_overlap_and_cover_all_words(self):
        words = [f"w{i}" for i in range(10)]
        chunks = self.ex.chunk_text(" ".join(words), max_words=4, overlap=1)
        self.assertEqual(chunks, ["w0 w1 w2 w3", "w3 w4 w5 w6", "w6 w7 w8 w9"])
        self.assertEqual(self.ex.chunk_text("a b", max_words=4, overlap=1), ["a b"])
        self.assertEqual(self.ex.chunk_text("   "), [])
        with self.assertRaises(ValueError):
            self.ex.chunk_text("a", max_words=3, overlap=3)

    def test_cosine_similarity(self):
        self.assertAlmostEqual(self.ex.cosine_similarity([1, 2], [2, 4]), 1.0)
        self.assertAlmostEqual(self.ex.cosine_similarity([1, 0], [0, 1]), 0.0)
        self.assertAlmostEqual(self.ex.cosine_similarity([1, 0], [-1, 0]), -1.0)
        self.assertEqual(self.ex.cosine_similarity([0, 0], [1, 1]), 0.0)
        with self.assertRaises(ValueError):
            self.ex.cosine_similarity([1], [1, 2])

    def test_retrieval_ranks_by_cosine_and_generation_gets_top_chunks(self):
        prompts = []
        result = self.ex.answer_question(
            "How many vacation days do employees get?", self.ex.SAMPLE_DOCS,
            embed_fn=self.fake_embed, generate_fn=lambda p: prompts.append(p) or " 18 days [1] ", k=2,
        )
        self.assertEqual(result["chunks_indexed"], len(self.ex.SAMPLE_DOCS))
        self.assertEqual(result["sources"][0]["source"], "vacation.md")
        self.assertGreater(result["sources"][0]["score"], result["sources"][1]["score"])
        self.assertEqual(result["answer"], "18 days [1]")
        self.assertEqual(len(prompts), 1)
        self.assertIn("[1] (vacation.md) Vacation policy.", prompts[0])
        self.assertIn("Question: How many vacation days do employees get?", prompts[0])

        other = self.ex.answer_question("expense receipts", self.ex.SAMPLE_DOCS, self.fake_embed,
                                        generate_fn=lambda p: self.fail("generate called"), retrieve_only=True)
        self.assertEqual(other["sources"][0]["source"], "expenses.md")
        self.assertNotIn("answer", other)

    def test_build_index_rejects_wrong_vector_count(self):
        with self.assertRaises(RuntimeError):
            self.ex.build_index({"a.md": "one two"}, embed_fn=lambda texts: [])

    def test_container_url_rewrites_only_loopback(self):
        self.assertEqual(self.ex.container_url("http://127.0.0.1:11434"), "http://host.docker.internal:11434")
        self.assertEqual(self.ex.container_url("http://localhost:11434/"), "http://host.docker.internal:11434/")
        self.assertEqual(self.ex.container_url("http://10.0.0.5:11434"), "http://10.0.0.5:11434")

    def test_load_docs_reads_text_and_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "a.md").write_text("alpha")
            Path(tmp, "sub").mkdir()
            Path(tmp, "sub", "b.txt").write_text("beta")
            Path(tmp, "c.bin").write_text("ignored")
            self.assertEqual(self.ex.load_docs(tmp), {"a.md": "alpha", os.path.join("sub", "b.txt"): "beta"})

    def test_ollama_client_payloads(self):
        calls = []

        def fake_post(url, payload, timeout=120.0):
            calls.append((url, payload))
            return {"embeddings": [[1.0]]} if url.endswith("/api/embed") else {"response": "ok"}

        with patch.object(self.ex, "_post_json", fake_post):
            self.assertEqual(self.ex.ollama_embed("http://h:1/", "emb", ["t"]), [[1.0]])
            self.assertEqual(self.ex.ollama_generate("http://h:1", "gen", "p"), "ok")
        self.assertEqual(calls[0], ("http://h:1/api/embed", {"model": "emb", "input": ["t"]}))
        self.assertEqual(calls[1][0], "http://h:1/api/generate")
        self.assertFalse(calls[1][1]["stream"])


class GpuInferenceLogicTests(unittest.TestCase):
    def test_select_device_fails_closed_without_cuda(self):
        ex = _load("05_gpu_inference_api/infer.py", "example_05_infer")
        self.assertEqual(ex.select_device(True, False), "cuda")
        self.assertEqual(ex.select_device(True, True), "cuda")
        self.assertEqual(ex.select_device(False, True), "cpu")
        with self.assertRaises(RuntimeError):
            ex.select_device(False, False)

    def test_gpu_requested_unless_cpu_explicitly_allowed(self):
        with patch.dict(os.environ, {"GPU_EXAMPLE_ALLOW_CPU": ""}):
            ex = _load("05_gpu_inference_api/infer.py", "example_05_infer_gpu")
        self.assertEqual(ex.generate.gpu, "any")
        self.assertEqual(ex.generate.secrets[0].env_vars["GPU_EXAMPLE_ALLOW_CPU"], "0")
        self.assertIn("transformers>=4.40,<5", ex.image.pip_packages)
        with patch.dict(os.environ, {"GPU_EXAMPLE_ALLOW_CPU": "1"}):
            ex_cpu = _load("05_gpu_inference_api/infer.py", "example_05_infer_cpu")
        self.assertIs(ex_cpu.generate.gpu, False)
        self.assertEqual(ex_cpu.generate.secrets[0].env_vars["GPU_EXAMPLE_ALLOW_CPU"], "1")


class PrivateChatLogicTests(unittest.TestCase):
    def test_chat_payload_and_response_parsing(self):
        ex = _load("01_private_chat/chat.py", "example_01_chat")
        payload = ex.build_chat_payload("m", "hi")
        self.assertEqual(payload["messages"][-1], {"role": "user", "content": "hi"})
        self.assertFalse(payload["stream"])
        self.assertEqual(ex.parse_chat_response({"message": {"content": " hello "}}), "hello")
        with self.assertRaises(RuntimeError):
            ex.parse_chat_response({"error": "model not found"})
        with self.assertRaises(ValueError):
            ex.build_chat_payload("m", "  ")


if __name__ == "__main__":
    unittest.main()
