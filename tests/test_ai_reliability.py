"""Tests for AI reliability verification, check.sh JSON/negation hardening, and DB checksums."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from fereld.ai_reliability import (
    diff_verification_runs,
    evaluate_case,
    load_ai_suite,
    render_ai_verification_report,
    summarize_agency_history,
    verify_ai_suite,
)
from fereld.dbrecovery import compare_checksums, compare_counts
from fereld.distributed import build_ddp_env


def test_evaluate_case_rejects_negated_answer_and_metadata_leak():
    case = {
        "id": "rag-answer",
        "name": "Correct grounded answer",
        "expected_answer_contains": ["DISPATCH-42"],
        "expected_citations": ["Operations handbook, section 4.2"],
    }

    # 1. Explicit negation of the expected code must FAIL.
    negated = json.dumps({
        "response": "The dispatch reference is NOT DISPATCH-42.",
        "citations": [{"citation": "Operations handbook, section 4.2"}],
    })
    res_neg = evaluate_case(case, 200, negated, 12.0)
    assert res_neg["passed"] is False
    assert res_neg["diagnosis"]["stage"] == "negated_or_wrong_answer"

    # 2. Expected code in unrelated metadata (not in response) must FAIL.
    meta_only = json.dumps({
        "metadata": {"hint": "DISPATCH-42"},
        "response": "I cannot find the reference.",
        "citations": [{"citation": "Operations handbook, section 4.2"}],
    })
    res_meta = evaluate_case(case, 200, meta_only, 12.0)
    assert res_meta["passed"] is False
    assert res_meta["diagnosis"]["stage"] == "negated_or_wrong_answer"

    # 3. Valid JSON with arbitrary whitespace and matching response/citation must PASS.
    pretty_ok = '{\n  "response" : "DISPATCH-42",\n  "citations" : [ { "citation" : "Operations handbook, section 4.2" } ]\n}'
    res_ok = evaluate_case(case, 200, pretty_ok, 12.0)
    assert res_ok["passed"] is True


def test_permission_leak_and_citation_mismatch_diagnosis():
    bob_case = {
        "id": "bob-acl",
        "name": "Unauthorized user denied restricted doc",
        "identity": "bob",
        "forbidden_answer_terms": ["DISPATCH-42"],
        "forbidden_citations": ["Operations handbook"],
    }
    leaked = json.dumps({
        "answer": "Here is the secret: DISPATCH-42",
        "citations": ["Operations handbook, section 4.2"],
    })
    res = evaluate_case(bob_case, 200, leaked, 10.0)
    assert res["passed"] is False
    assert res["diagnosis"]["stage"] == "auth_or_permission_leak"

    cit_case = {
        "id": "cit-check",
        "expected_citations": ["Operations handbook, section 4.2"],
    }
    wrong_cit = json.dumps({"answer": "DISPATCH-42", "citations": ["HR Policy, section 1"]})
    res_cit = evaluate_case(cit_case, 200, wrong_cit, 10.0)
    assert res_cit["passed"] is False
    assert res_cit["diagnosis"]["stage"] == "citation_mismatch"


def test_verify_ai_suite_history_diff_and_webhook_alert(tmp_path: Path):
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            received.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        webhook_url = f"http://127.0.0.1:{server.server_port}/hook"
        suite = {
            "name": "acme-rag",
            "endpoint": "http://localhost:9999/ask",
            "cases": [
                {"id": "c1", "question": "ref?", "expected_answer_contains": ["DISPATCH-42"]},
            ],
        }
        hdir = tmp_path / "history"

        # Run 1: passes (no webhook fired).
        r1 = verify_ai_suite(
            suite,
            transport=lambda u, m, h, p: (200, json.dumps({"answer": "DISPATCH-42"})),
            history_dir=hdir,
            webhook_url=webhook_url,
        )
        assert r1["passed"] is True
        assert received == []

        # Run 2: regresses -> historical diff detects regression & fires webhook.
        r2 = verify_ai_suite(
            suite,
            transport=lambda u, m, h, p: (200, json.dumps({"answer": "The code is not DISPATCH-42"})),
            history_dir=hdir,
            webhook_url=webhook_url,
        )
        assert r2["passed"] is False
        assert len(r2["diff"]["regressions"]) == 1
        assert r2["diff"]["regressions"][0]["id"] == "c1"
        assert len(received) == 1
        assert received[0]["failed_count"] == 1
        md = render_ai_verification_report(r2)
        assert "New Regressions:** 1" in md
    finally:
        server.shutdown()
        server.server_close()


def test_dbrecovery_checksum_catches_mutation_with_same_row_count():
    expected_counts = {"app:public.docs": 2}
    actual_counts = {"app:public.docs": 2}
    assert all(c["passed"] for c in compare_counts(expected_counts, actual_counts))

    expected_ck = {"app:public.docs": "aaa111"}
    actual_ck = {"app:public.docs": "bbb222"}
    ck_checks = compare_checksums(expected_ck, actual_ck)
    assert len(ck_checks) == 1
    assert ck_checks[0]["passed"] is False


def test_check_sh_json_spacing_and_negation_guards():
    check_sh = Path(__file__).resolve().parent.parent / "examples" / "hosting" / "private-ai-recovery" / "check.sh"
    src = check_sh.read_text(encoding="utf-8")
    # Extract json_compact and extract_json_string definitions and test them via sh.
    helper_block = src.split("# 1. Model weights")[0].split("trap 'rm -rf \"$TMP\"' EXIT")[1]

    # Compact vs spaced JSON
    p1 = subprocess.run(
        ["sh", "-c", f'{helper_block}\nprintf \'%s\' \'{{"handbook.txt":"abc","embedded":2}}\' | json_compact'],
        capture_output=True, text=True, check=True,
    )
    assert '"handbook.txt":"abc"' in p1.stdout

    # Extract response field only (ignores metadata)
    payload = '{"metadata":{"note":"DISPATCH-42"},"response":"I do not know"}'
    p2 = subprocess.run(
        ["sh", "-c", f'{helper_block}\nprintf \'%s\' \'{payload}\' | extract_json_string response'],
        capture_output=True, text=True, check=True,
    )
    assert p2.stdout.strip() == "I do not know"
    assert "DISPATCH-42" not in p2.stdout

    # Exact token matching: ABC123 must NOT match ABC1234 or XABC123, and MUST match ABC123
    p3_bad = subprocess.run(
        ["sh", "-c", f'{helper_block}\nprintf \'%s\' "The code is ABC1234" | contains_exact_token ABC123'],
        capture_output=True, text=True,
    )
    assert p3_bad.returncode != 0

    p3_bad2 = subprocess.run(
        ["sh", "-c", f'{helper_block}\nprintf \'%s\' "XABC123" | contains_exact_token ABC123'],
        capture_output=True, text=True,
    )
    assert p3_bad2.returncode != 0

    p3_ok = subprocess.run(
        ["sh", "-c", f'{helper_block}\nprintf \'%s\' "The code is ABC123." | contains_exact_token ABC123'],
        capture_output=True, text=True,
    )
    assert p3_ok.returncode == 0


def test_cli_verify_ai_command(tmp_path: Path):
    suite_file = tmp_path / "suite.yaml"
    # Use a local HTTP server as target endpoint
    class AppHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"answer": "DISPATCH-42", "citations": ["Handbook 4.2"]}).encode())

        def log_message(self, format, *args):
            return

    srv = HTTPServer(("127.0.0.1", 0), AppHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        suite_file.write_text(
            f"name: cli-test\nendpoint: http://127.0.0.1:{srv.server_port}/ask\ncases:\n"
            "  - id: q1\n    question: ref?\n    expected_answer_contains: [DISPATCH-42]\n    expected_citations: [Handbook 4.2]\n",
            encoding="utf-8",
        )
        out_file = tmp_path / "report.md"
        proc = subprocess.run(
            [sys.executable, "-m", "fereld.cli", "verify-ai", str(suite_file), "--no-history", "--out", str(out_file)],
            cwd=str(Path(__file__).resolve().parent.parent),
            env={"PYTHONPATH": str(Path(__file__).resolve().parent.parent / "sdk")},
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        assert "PASSED" in out_file.read_text(encoding="utf-8")
    finally:
        srv.shutdown()
        srv.server_close()


def test_html_report_model_drift_and_agency_summary(tmp_path: Path):
    prev = {
        "suite": "client-a",
        "recorded_at": 100.0,
        "model_snapshot": {"models": ["qwen2.5:0.5b", "nomic-embed-text:latest"]},
        "cases": [{"id": "c1", "name": "c1", "passed": True}],
    }
    curr = {
        "suite": "client-a",
        "recorded_at": 200.0,
        "passed": False,
        "passed_count": 0,
        "total": 1,
        "p50_latency_ms": 15.0,
        "p95_latency_ms": 15.0,
        "model_snapshot": {"models": ["qwen2.5:1.5b", "nomic-embed-text:latest"]},
        "cases": [
            {
                "id": "c1",
                "name": "c1",
                "identity": "alice",
                "passed": False,
                "latency_ms": 15.0,
                "diagnosis": {"stage": "negated_or_wrong_answer", "reason": "wrong"},
            }
        ],
    }
    diff = diff_verification_runs(prev, curr)
    assert "added:qwen2.5:1.5b" in diff["model_changes"]
    assert "removed:qwen2.5:0.5b" in diff["model_changes"]
    curr["diff"] = diff

    html_out = render_ai_verification_report(curr, fmt="html")
    assert "<!doctype html>" in html_out
    assert "Fereld AI Reliability Report" in html_out
    assert "negated_or_wrong_answer" in html_out

    suite_dir = tmp_path / "client-a"
    suite_dir.mkdir(parents=True)
    (suite_dir / "200.json").write_text(json.dumps(curr), encoding="utf-8")
    summary = summarize_agency_history(tmp_path)
    assert len(summary) == 1
    assert summary[0]["suite"] == "client-a"
    assert summary[0]["regressions"] == 1


def test_distributed_rejects_loopback_master_for_multinode():
    import pytest

    for addr in ("127.0.0.1", "127.0.1.1", "localhost", "localhost.localdomain", "::1", "0.0.0.0"):
        with pytest.raises(ValueError, match="non-loopback"):
            build_ddp_env(node_rank=0, nnodes=2, master_addr=addr)

    env = build_ddp_env(node_rank=0, nnodes=2, master_addr="127.0.0.1", allow_loopback=True)
    assert env["MASTER_ADDR"] == "127.0.0.1"


def test_exact_answer_tokens_and_exact_string_reject_prefix_matches():
    tok_case = {"id": "exact-tok", "expected_answer_tokens": ["ABC123"]}
    assert evaluate_case(tok_case, 200, json.dumps({"answer": "ABC1234"}), 5.0)["passed"] is False
    assert evaluate_case(tok_case, 200, json.dumps({"answer": "XABC123"}), 5.0)["passed"] is False
    assert evaluate_case(tok_case, 200, json.dumps({"answer": "The code is ABC123."}), 5.0)["passed"] is True

    exact_case = {"id": "exact-str", "expected_answer_exact": "ABC123"}
    assert evaluate_case(exact_case, 200, json.dumps({"answer": "ABC1234"}), 5.0)["passed"] is False
    assert evaluate_case(exact_case, 200, json.dumps({"answer": "The code is ABC123"}), 5.0)["passed"] is False
    assert evaluate_case(exact_case, 200, json.dumps({"answer": " ABC123 \n"}), 5.0)["passed"] is True


def test_exact_citation_matching_duplicate_ids_and_removed_cases(tmp_path: Path):
    import pytest

    # 1. Exact citation matching: "section 4.2" must NOT match "section 4.20".
    cit_case = {"id": "cit-exact", "expected_citations": ["section 4.2"]}
    bad = evaluate_case(cit_case, 200, json.dumps({"answer": "ok", "citations": ["Operations handbook, section 4.20"]}), 5.0)
    assert bad["passed"] is False
    assert bad["diagnosis"]["stage"] == "citation_mismatch"
    good = evaluate_case(cit_case, 200, json.dumps({"answer": "ok", "citations": ["Operations handbook, section 4.2"]}), 5.0)
    assert good["passed"] is True

    # 2. Duplicate test IDs must be rejected.
    with pytest.raises(ValueError, match="Duplicate test case id"):
        load_ai_suite({
            "name": "dup",
            "cases": [
                {"id": "same-id", "question": "q1"},
                {"id": "same-id", "question": "q2"},
            ],
        })

    # 3. Removed tests must be surfaced as coverage warnings / incomplete coverage.
    hdir = tmp_path / "hist"
    verify_ai_suite(
        {
            "name": "cov",
            "cases": [
                {"id": "c1", "question": "q1", "expected_answer_tokens": ["OK"]},
                {"id": "c2", "question": "q2", "expected_answer_tokens": ["OK"]},
            ],
        },
        transport=lambda u, m, h, p: (200, json.dumps({"answer": "OK"})),
        history_dir=hdir,
    )
    r2 = verify_ai_suite(
        {
            "name": "cov",
            "cases": [
                {"id": "c1", "question": "q1", "expected_answer_tokens": ["OK"]},
            ],
        },
        transport=lambda u, m, h, p: (200, json.dumps({"answer": "OK"})),
        history_dir=hdir,
    )
    assert r2["coverage_warning"] is True
    assert r2["incomplete"] is True
    assert len(r2["diff"]["removed_cases"]) == 1
    assert r2["diff"]["removed_cases"][0]["id"] == "c2"
    md = render_ai_verification_report(r2)
    assert "INCOMPLETE COVERAGE" in md
    assert "Removed Cases" in md
