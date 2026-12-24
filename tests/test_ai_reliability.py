"""Tests for AI reliability verification, check.sh JSON/negation hardening, and DB checksums.

Written using unittest.TestCase so both `python -m unittest discover` and `pytest` run all tests.
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SDK_DIR = ROOT / "sdk"
if str(SDK_DIR) not in sys.path:
    sys.path.insert(0, str(SDK_DIR))

from fereld.ai_reliability import (  # noqa: E402
    diff_verification_runs,
    evaluate_case,
    load_ai_suite,
    render_ai_verification_report,
    summarize_agency_history,
    verify_ai_suite,
)
from fereld.cli import main as cli_main  # noqa: E402
from fereld.dbrecovery import compare_checksums, compare_counts  # noqa: E402
from fereld.distributed import build_ddp_env  # noqa: E402


class AiReliabilityTests(unittest.TestCase):
    def test_evaluate_case_rejects_negated_answer_and_metadata_leak(self):
        case = {
            "id": "rag-answer",
            "name": "Correct grounded answer",
            "expected_answer_contains": ["DISPATCH-42"],
            "expected_citations": ["Operations handbook, section 4.2"],
        }

        negated = json.dumps({
            "response": "The dispatch reference is NOT DISPATCH-42.",
            "citations": [{"citation": "Operations handbook, section 4.2"}],
        })
        res_neg = evaluate_case(case, 200, negated, 12.0)
        self.assertFalse(res_neg["passed"])
        self.assertEqual(res_neg["diagnosis"]["stage"], "negated_or_wrong_answer")

        meta_only = json.dumps({
            "metadata": {"hint": "DISPATCH-42"},
            "response": "I cannot find the reference.",
            "citations": [{"citation": "Operations handbook, section 4.2"}],
        })
        res_meta = evaluate_case(case, 200, meta_only, 12.0)
        self.assertFalse(res_meta["passed"])
        self.assertEqual(res_meta["diagnosis"]["stage"], "negated_or_wrong_answer")

        # Negation in an earlier clause must not falsely reject a valid answer in the next clause.
        two_clause = json.dumps({
            "response": "Do not use OLD-99; the active code is DISPATCH-42.",
            "citations": [{"citation": "Operations handbook, section 4.2"}],
        })
        self.assertTrue(evaluate_case(case, 200, two_clause, 12.0)["passed"])

        # Post-token negation in the same clause must still be rejected.
        post_neg = json.dumps({
            "response": "DISPATCH-42 is not valid anymore.",
            "citations": [{"citation": "Operations handbook, section 4.2"}],
        })
        self.assertFalse(evaluate_case(case, 200, post_neg, 12.0)["passed"])

        pretty_ok = '{\n  "response" : "DISPATCH-42",\n  "citations" : [ { "citation" : "Operations handbook, section 4.2" } ]\n}'
        self.assertTrue(evaluate_case(case, 200, pretty_ok, 12.0)["passed"])

    def test_permission_leak_and_citation_mismatch_diagnosis(self):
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
        self.assertFalse(res["passed"])
        self.assertEqual(res["diagnosis"]["stage"], "auth_or_permission_leak")

        cit_case = {
            "id": "cit-check",
            "expected_citations": ["Operations handbook, section 4.2"],
        }
        wrong_cit = json.dumps({"answer": "DISPATCH-42", "citations": ["HR Policy, section 1"]})
        res_cit = evaluate_case(cit_case, 200, wrong_cit, 10.0)
        self.assertFalse(res_cit["passed"])
        self.assertEqual(res_cit["diagnosis"]["stage"], "citation_mismatch")

    def test_verify_ai_suite_history_diff_and_webhook_alert(self):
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
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                webhook_url = f"http://127.0.0.1:{server.server_port}/hook"
                suite = {
                    "name": "acme-rag",
                    "endpoint": "http://localhost:9999/ask",
                    "cases": [
                        {"id": "c1", "question": "ref?", "expected_answer_contains": ["DISPATCH-42"]},
                    ],
                }
                hdir = Path(tmp) / "history"

                r1 = verify_ai_suite(
                    suite,
                    transport=lambda u, m, h, p: (200, json.dumps({"answer": "DISPATCH-42"})),
                    history_dir=hdir,
                    webhook_url=webhook_url,
                )
                self.assertTrue(r1["passed"])
                self.assertEqual(received, [])

                r2 = verify_ai_suite(
                    suite,
                    transport=lambda u, m, h, p: (200, json.dumps({"answer": "The code is not DISPATCH-42"})),
                    history_dir=hdir,
                    webhook_url=webhook_url,
                )
                self.assertFalse(r2["passed"])
                self.assertEqual(len(r2["diff"]["regressions"]), 1)
                self.assertEqual(r2["diff"]["regressions"][0]["id"], "c1")
                self.assertEqual(len(received), 1)
                self.assertEqual(received[0]["failed_count"], 1)
                md = render_ai_verification_report(r2)
                self.assertIn("New Regressions:** 1", md)
        finally:
            server.shutdown()
            server.server_close()

    def test_dbrecovery_checksum_catches_mutation_with_same_row_count(self):
        expected_counts = {"app:public.docs": 2}
        actual_counts = {"app:public.docs": 2}
        self.assertTrue(all(c["passed"] for c in compare_counts(expected_counts, actual_counts)))

        expected_ck = {"app:public.docs": "aaa111"}
        actual_ck = {"app:public.docs": "bbb222"}
        ck_checks = compare_checksums(expected_ck, actual_ck)
        self.assertEqual(len(ck_checks), 1)
        self.assertFalse(ck_checks[0]["passed"])

    def test_check_sh_json_spacing_and_negation_guards(self):
        check_sh = ROOT / "examples" / "hosting" / "private-ai-recovery" / "check.sh"
        src = check_sh.read_text(encoding="utf-8")
        helper_block = src.split("# 1. Model weights")[0].split("trap 'rm -rf \"$TMP\"' EXIT")[1]

        p1 = subprocess.run(
            ["sh", "-c", f'{helper_block}\nprintf \'%s\' \'{{"handbook.txt":"abc","embedded":2}}\' | json_compact'],
            capture_output=True, text=True, check=True,
        )
        self.assertIn('"handbook.txt":"abc"', p1.stdout)

        payload = '{"metadata":{"note":"DISPATCH-42"},"response":"I do not know"}'
        p2 = subprocess.run(
            ["sh", "-c", f'{helper_block}\nprintf \'%s\' \'{payload}\' | extract_json_string response'],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(p2.stdout.strip(), "I do not know")
        self.assertNotIn("DISPATCH-42", p2.stdout)

        p3_bad = subprocess.run(
            ["sh", "-c", f'{helper_block}\nprintf \'%s\' "The code is ABC1234" | contains_exact_token ABC123'],
            capture_output=True, text=True,
        )
        self.assertNotEqual(p3_bad.returncode, 0)

        p3_bad2 = subprocess.run(
            ["sh", "-c", f'{helper_block}\nprintf \'%s\' "XABC123" | contains_exact_token ABC123'],
            capture_output=True, text=True,
        )
        self.assertNotEqual(p3_bad2.returncode, 0)

        p3_ok = subprocess.run(
            ["sh", "-c", f'{helper_block}\nprintf \'%s\' "The code is ABC123." | contains_exact_token ABC123'],
            capture_output=True, text=True,
        )
        self.assertEqual(p3_ok.returncode, 0)

    def test_cli_verify_ai_command(self):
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
            with tempfile.TemporaryDirectory() as tmp:
                suite_file = Path(tmp) / "suite.yaml"
                suite_file.write_text(
                    f"name: cli-test\nendpoint: http://127.0.0.1:{srv.server_port}/ask\ncases:\n"
                    "  - id: q1\n    question: ref?\n    expected_answer_contains: [DISPATCH-42]\n    expected_citations: [Handbook 4.2]\n",
                    encoding="utf-8",
                )
                out_file = Path(tmp) / "report.md"
                proc = subprocess.run(
                    [sys.executable, "-m", "fereld.cli", "verify-ai", str(suite_file), "--no-history", "--out", str(out_file)],
                    cwd=str(ROOT),
                    env={"PYTHONPATH": str(SDK_DIR)},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("PASSED", out_file.read_text(encoding="utf-8"))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_html_report_model_drift_and_agency_summary(self):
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
        self.assertIn("added:qwen2.5:1.5b", diff["model_changes"])
        self.assertIn("removed:qwen2.5:0.5b", diff["model_changes"])
        curr["diff"] = diff

        html_out = render_ai_verification_report(curr, fmt="html")
        self.assertIn("<!doctype html>", html_out)
        self.assertIn("Fereld AI Reliability Report", html_out)
        self.assertIn("negated_or_wrong_answer", html_out)

        with tempfile.TemporaryDirectory() as tmp:
            suite_dir = Path(tmp) / "client-a"
            suite_dir.mkdir(parents=True)
            (suite_dir / "200.json").write_text(json.dumps(curr), encoding="utf-8")
            summary = summarize_agency_history(tmp)
            self.assertEqual(len(summary), 1)
            self.assertEqual(summary[0]["suite"], "client-a")
            self.assertEqual(summary[0]["regressions"], 1)

    def test_distributed_rejects_loopback_master_for_multinode(self):
        for addr in ("127.0.0.1", "127.0.1.1", "localhost", "localhost.localdomain", "::1", "0.0.0.0"):
            with self.assertRaisesRegex(ValueError, "non-loopback"):
                build_ddp_env(node_rank=0, nnodes=2, master_addr=addr)

        env = build_ddp_env(node_rank=0, nnodes=2, master_addr="127.0.0.1", allow_loopback=True)
        self.assertEqual(env["MASTER_ADDR"], "127.0.0.1")

    def test_exact_answer_tokens_and_exact_string_reject_prefix_matches(self):
        tok_case = {"id": "exact-tok", "expected_answer_tokens": ["ABC123"]}
        self.assertFalse(evaluate_case(tok_case, 200, json.dumps({"answer": "ABC1234"}), 5.0)["passed"])
        self.assertFalse(evaluate_case(tok_case, 200, json.dumps({"answer": "XABC123"}), 5.0)["passed"])
        self.assertTrue(evaluate_case(tok_case, 200, json.dumps({"answer": "The code is ABC123."}), 5.0)["passed"])

        exact_case = {"id": "exact-str", "expected_answer_exact": "ABC123"}
        self.assertFalse(evaluate_case(exact_case, 200, json.dumps({"answer": "ABC1234"}), 5.0)["passed"])
        self.assertFalse(evaluate_case(exact_case, 200, json.dumps({"answer": "The code is ABC123"}), 5.0)["passed"])
        self.assertTrue(evaluate_case(exact_case, 200, json.dumps({"answer": " ABC123 \n"}), 5.0)["passed"])

    def test_exact_citation_matching_duplicate_ids_and_removed_cases(self):
        cit_case = {"id": "cit-exact", "expected_citations": ["section 4.2"]}
        bad = evaluate_case(cit_case, 200, json.dumps({"answer": "ok", "citations": ["Operations handbook, section 4.20"]}), 5.0)
        self.assertFalse(bad["passed"])
        self.assertEqual(bad["diagnosis"]["stage"], "citation_mismatch")
        good = evaluate_case(cit_case, 200, json.dumps({"answer": "ok", "citations": ["Operations handbook, section 4.2"]}), 5.0)
        self.assertTrue(good["passed"])

        with self.assertRaisesRegex(ValueError, "Duplicate test case id"):
            load_ai_suite({
                "name": "dup",
                "cases": [
                    {"id": "same-id", "question": "q1"},
                    {"id": "same-id", "question": "q2"},
                ],
            })

        with tempfile.TemporaryDirectory() as tmp:
            hdir = Path(tmp) / "hist"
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
            self.assertTrue(r2["coverage_warning"])
            self.assertTrue(r2["incomplete"])
            self.assertFalse(r2["passed"])
            self.assertEqual(len(r2["diff"]["removed_cases"]), 1)
            self.assertEqual(r2["diff"]["removed_cases"][0]["id"], "c2")
            md = render_ai_verification_report(r2)
            self.assertIn("INCOMPLETE COVERAGE", md)
            self.assertIn("Removed Cases", md)

    def _run(self, cases, history_dir, body=None, **kwargs):
        reply = json.dumps(body if body is not None else {"answer": "OK"})
        return verify_ai_suite(
            {"name": "cov", "cases": cases, **kwargs.pop("suite", {})},
            transport=lambda u, m, h, p: (200, reply),
            history_dir=history_dir,
            **kwargs,
        )

    def test_removed_case_fails_every_run_until_accepted(self):
        c1 = {"id": "c1", "question": "q1", "expected_answer_tokens": ["OK"]}
        c2 = {"id": "c2", "question": "q2", "expected_answer_tokens": ["OK"]}
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(self._run([c1, c2], tmp)["passed"])
            # Repeating the shortened suite must not turn it into the new baseline.
            for _ in range(3):
                res = self._run([c1], tmp)
                self.assertFalse(res["passed"])
                self.assertTrue(res["incomplete"])
                self.assertEqual([c["id"] for c in res["diff"]["removed_cases"]], ["c2"])
                self.assertIn("FAILED (INCOMPLETE COVERAGE)", render_ai_verification_report(res))
            # Restoring the case clears the failure.
            self.assertTrue(self._run([c1, c2], tmp)["passed"])
            # A deliberate removal is approved once and then stays approved.
            self.assertTrue(self._run([c1], tmp, accept_removed=True)["passed"])
            after = self._run([c1], tmp)
            self.assertTrue(after["passed"])
            self.assertFalse(after["incomplete"])

    def test_case_without_credentials_fails_and_is_not_sent(self):
        sent = []

        def transport(url, method, headers, payload):
            sent.append(headers)
            return 403, "{}"

        os.environ.pop("FERELD_TEST_UNSET", None)
        identities = {
            "unset-env": {"token_env": "FERELD_TEST_UNSET"},
            "unexpanded": {"token": "${FERELD_TEST_UNSET}"},
            "blank": {"token": ""},
            "blank-header": {"headers": {"X-Api-Key": "${FERELD_TEST_UNSET:-}"}},
        }
        for name in [*identities, "undeclared"]:
            with self.subTest(identity=name):
                res = verify_ai_suite(
                    {"name": "ids", "identities": identities,
                     "cases": [{"id": "x", "identity": name, "question": "q", "expected_status": 403}]},
                    transport=transport,
                    save_history=False,
                )
                self.assertFalse(res["passed"])
                self.assertEqual(res["cases"][0]["diagnosis"]["stage"], "identity_unverified")
        self.assertEqual(sent, [])

        # Real credentials and deliberately anonymous cases still run.
        for name, cfg in (("bob", {"token": "t"}), ("anonymous", {})):
            res = verify_ai_suite(
                {"name": "ids", "identities": {name: {**cfg, "expect_rejected": True}},
                 "cases": [{"id": "x", "identity": name, "question": "q", "expected_status": 403}]},
                transport=transport,
                save_history=False,
            )
            self.assertTrue(res["passed"])
        self.assertEqual([h.get("Authorization") for h in sent], ["Bearer t", None])

    def test_forbidden_content_is_found_anywhere_in_the_response(self):
        case = {"id": "acl", "answer_field": "0.body", "forbidden_answer_terms": ["ABC123"],
                "forbidden_citations": ["Operations handbook"]}
        public = {"body": "Public", "citation": "Notice"}
        leaks = {
            "second row": [public, {"body": "Code ABC123", "citation": "Notice"}],
            "metadata": [{**public, "metadata": {"hint": ["abc123"]}}],
            "second row citation": [public, {"body": "x", "citation": "Operations handbook, section 4.2"}],
        }
        for name, body in leaks.items():
            with self.subTest(leak=name):
                res = evaluate_case(case, 200, json.dumps(body), 1.0)
                self.assertFalse(res["passed"])
                self.assertEqual(res["diagnosis"]["stage"], "auth_or_permission_leak")
        self.assertTrue(evaluate_case(case, 200, json.dumps([public, public]), 1.0)["passed"])
        # A narrow citations_field must not hide a forbidden source either.
        nested = {"results": [{"citations": ["Notice"]}, {"sources": [{"title": "Operations handbook"}]}]}
        self.assertFalse(
            evaluate_case({**case, "citations_field": "results.0.citations"}, 200, json.dumps(nested), 1.0)["passed"]
        )
        # Refusing by name is not a citation.
        refusal = {"answer": "You cannot read the Operations handbook.", "citations": []}
        self.assertTrue(evaluate_case({**case, "answer_field": "answer"}, 200, json.dumps(refusal), 1.0)["passed"])

    def test_every_cited_source_must_be_approved(self):
        case = {"id": "cit", "expected_citations": ["Chapter 4"]}

        def run(citations, **extra):
            body = json.dumps({"answer": "ok", "citations": citations})
            return evaluate_case({**case, **extra}, 200, body, 1.0)

        for extra in ("Chapter 99", {"citation": "Chapter 99"}, {"page": 99}, 99):
            for citations in (["Chapter 4", extra], [extra, "Chapter 4"]):
                with self.subTest(citations=citations):
                    res = run(citations)
                    self.assertFalse(res["passed"])
                    self.assertEqual(res["diagnosis"]["stage"], "unapproved_citation")
        self.assertTrue(run(["Chapter 4", "Chapter 4"])["passed"])
        self.assertTrue(run([{"id": 1, "title": "Manual", "citation": "Chapter 4"}])["passed"])
        self.assertTrue(run(["Chapter 4", "Chapter 5"], allowed_citations=["Chapter 5"])["passed"])
        self.assertFalse(run(["Chapter 5"], allowed_citations=["Chapter 5"])["passed"])
        self.assertTrue(run(["Chapter 4", "Chapter 99"], allow_extra_citations=True)["passed"])

        # allowed_citations can be set once for the whole suite.
        body = {"answer": "ok", "citations": ["Chapter 4", "Chapter 5"]}
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(self._run([case], tmp, body, suite={"allowed_citations": ["Chapter 5"]})["passed"])
            self.assertFalse(self._run([case], tmp, body)["passed"])

    def test_any_accepted_wording_passes(self):
        def run(answer, key="expected_answer_contains", expected=None):
            case = {"id": "w", key: [expected or ["30 days", "one month"]]}
            return evaluate_case(case, 200, json.dumps({"answer": answer}), 1.0)

        for answer in ("You have 30 days.", "Returns are accepted for ONE MONTH.", "30 days (one month)."):
            self.assertTrue(run(answer)["passed"], answer)
        for answer in ("You have 14 days.", "It is not one month.", "30 days. It is not one month."):
            res = run(answer)
            self.assertFalse(res["passed"], answer)
            self.assertEqual(res["diagnosis"]["stage"], "negated_or_wrong_answer")
        tokens = ("expected_answer_tokens", ["A1", "B2"])
        self.assertTrue(run("Use B2.", *tokens)["passed"])
        self.assertFalse(run("Use B22.", *tokens)["passed"])
        # Separate entries are still all required.
        both = {"id": "b", "expected_answer_contains": [["30 days", "one month"], "receipt"]}
        self.assertFalse(evaluate_case(both, 200, json.dumps({"answer": "30 days"}), 1.0)["passed"])
        self.assertTrue(evaluate_case(both, 200, json.dumps({"answer": "One month, with a receipt"}), 1.0)["passed"])

    def test_denial_needs_proof_that_the_token_works(self):
        denied = {"id": "admin", "identity": "bob", "question": "admin", "expected_status": [401, 403]}
        allowed = {"id": "public", "identity": "bob", "question": "public"}

        def run(cases, *, valid, identity=None):
            def transport(url, method, headers, payload):
                if not valid:
                    return 401, "{}"
                return (403, "{}") if payload["question"] == "admin" else (200, '{"answer": "ok"}')

            return verify_ai_suite(
                {"name": "exp", "identities": {"bob": {"token": "t", **(identity or {})}}, "cases": cases},
                transport=transport,
                save_history=False,
            )

        # An expired token is refused everywhere, so a denial on its own proves nothing.
        for valid in (True, False):
            res = run([denied], valid=valid)
            self.assertFalse(res["passed"])
            self.assertEqual(res["cases"][0]["diagnosis"]["stage"], "credential_unproven")
        self.assertEqual(run([denied, allowed], valid=False)["passed_count"], 0)
        self.assertTrue(run([denied, allowed], valid=True)["passed"])
        self.assertTrue(run([denied], valid=False, identity={"expect_rejected": True})["passed"])
        # Another role's success does not vouch for this one.
        res = verify_ai_suite(
            {"name": "exp", "identities": {"bob": {"token": "b"}, "amy": {"headers": {"X-Key": "a"}}},
             "cases": [denied, {**allowed, "identity": "amy"}]},
            transport=lambda u, m, h, p: (200, '{"answer": "ok"}') if "X-Key" in h else (403, "{}"),
            save_history=False,
        )
        self.assertEqual([c["passed"] for c in res["cases"]], [False, True])

    def test_suite_mistakes_that_would_check_nothing_are_rejected(self):
        os.environ.pop("FERELD_TEST_UNSET", None)
        for bad in (
            {"expected_answer_contains": "30 days"},
            {"forbidden_answer_terms": "S-7"},
            {"expected_answer_contains": [""]},
            {"expected_answer_contains": [[]]},
            {"expected_answer_tokens": [["ok", " "]]},
            {"expected_answer_contains": ["${FERELD_TEST_UNSET:-}"]},
            {"forbidden_answer_terms": ["${FERELD_TEST_UNSET}"]},
            {"forbidden_citations": [["a", "b"]]},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                load_ai_suite({"cases": [{"id": "x", **bad}]})
        with self.assertRaises(ValueError):
            load_ai_suite({"allowed_citations": "Chapter 4", "cases": [{"id": "x"}]})
        load_ai_suite({"cases": [{"id": "x", "expected_answer_contains": [30, ["30 days", "one month"]]}]})

    def test_bundled_private_ai_recovery_suite_matches_postgrest_and_expected_code(self):
        suite_path = ROOT / "examples" / "hosting" / "private-ai-recovery" / "ai-suite.yaml"
        old_code = os.environ.get("EXPECTED_CODE")
        os.environ["EXPECTED_CODE"] = "FX-12345ABCDE"
        try:
            suite = load_ai_suite(suite_path)
            self.assertTrue(suite["endpoint"].endswith("/rpc/search"))
            res = verify_ai_suite(
                suite,
                transport=lambda u, m, h, p: (
                    (200, json.dumps([{"id": 1, "citation": "Operations handbook, section 4.2", "body": "Ref FX-12345ABCDE"}]))
                    if h.get("Authorization") == "Bearer " else (401, json.dumps({"message": "unauthorized"}))
                ),
                save_history=False,
            )
            # In this fixture anonymous gets 401; alice & bob both have empty token_env in test env so verify directly:
            alice_case = suite["cases"][0]
            self.assertTrue(
                evaluate_case(
                    alice_case,
                    200,
                    json.dumps([{"id": 1, "citation": "Operations handbook, section 4.2", "body": "Ref FX-12345ABCDE"}]),
                    5.0,
                    default_answer_field=suite.get("answer_field"),
                    default_citations_field=suite.get("citations_field"),
                )["passed"]
            )
            # Generic answer without FX-12345ABCDE must fail even with valid citation.
            self.assertFalse(
                evaluate_case(
                    alice_case,
                    200,
                    json.dumps([{"id": 1, "citation": "Operations handbook, section 4.2", "body": "DISPATCH"}]),
                    5.0,
                    default_answer_field=suite.get("answer_field"),
                    default_citations_field=suite.get("citations_field"),
                )["passed"]
            )
            self.assertEqual(res["cases"][2]["status_code"], 401)
        finally:
            if old_code is None:
                os.environ.pop("EXPECTED_CODE", None)
            else:
                os.environ["EXPECTED_CODE"] = old_code

class VerifyCommandTests(unittest.TestCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with patch.object(sys, "argv", ["fereld", "verify-ai", *argv]), redirect_stdout(out), redirect_stderr(err):
            try:
                cli_main()
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue()

    def test_demo_passes_the_good_release_and_blocks_the_bad_one(self):
        code, out = self.run_cli("--demo")
        self.assertEqual(code, 0, out)
        good, bad = out.split("Release 2:")
        self.assertNotIn("FAIL", good)
        self.assertEqual(re.findall(r"FAIL  (.+)", bad),
                         ["Refund answer uses the current policy", "Guest cannot read salary bands"])

    def test_refusals_say_what_to_fix_without_printing_the_suite(self):
        with tempfile.TemporaryDirectory() as tmp:
            suite = Path(tmp) / "suite.yaml"
            suite.write_text("name: x\ntoken: {a: hidden-token, b: is it?, c: d}\n")
            code, _ = self.run_cli(str(suite))
            self.assertIn("not valid YAML at line 2", code)
            self.assertNotIn("hidden", code)
            suite.write_text("name: x\nendpoint: http://127.0.0.1:9\ncases:\n  - {id: a, question: q, expected_answer_contains: hidden-token}\n")
            code, _ = self.run_cli(str(suite))
            self.assertIn("must be a list", code)
            self.assertNotIn("hidden", code)
            suite.write_text("name: x\ncases:\n  - {id: a, question: q}\n")
            self.assertIn("Missing endpoint", self.run_cli(str(suite), "--no-history")[0])
            self.assertIn("File not found", self.run_cli(str(Path(tmp) / "none.yaml"))[0])
            self.assertIn("--demo", self.run_cli()[0])

    def test_a_negative_wording_is_not_reversed_by_a_leading_no(self):
        case = {"id": "water", "expected_answer_contains": [["not cover", "excluded"]]}
        for text, passed in (("No, the warranty does not cover water damage.", True),
                             ("The warranty covers water damage.", False),
                             ("Water damage is not excluded.", False)):
            with self.subTest(text=text):
                self.assertEqual(evaluate_case(case, 200, json.dumps({"answer": text}), 1.0)["passed"], passed)

    def test_rewording_between_repeats_can_be_allowed(self):
        def run(answers, **options):
            replies = iter(answers)
            suite = {"name": "x", "endpoint": "http://x/ask", "answer_field": "answer", "citations_field": "sources",
                     "cases": [{"id": "a", "question": "q", "expected_answer_contains": ["30 days"]}], **options}
            return verify_ai_suite(suite, transport=lambda *_: (200, json.dumps(next(replies))), save_history=False, repeat=2)
        reworded = [{"answer": "30 days.", "sources": ["a"]}, {"answer": "You have 30 days.", "sources": ["a"]}]
        self.assertFalse(run(reworded)["passed"])
        self.assertTrue(run(reworded, allow_rewording=True)["passed"])
        self.assertFalse(run([reworded[0], {"answer": "60 days.", "sources": ["a"]}], allow_rewording=True)["passed"])
        self.assertFalse(run([reworded[0], {**reworded[1], "sources": ["b"]}], allow_rewording=True)["passed"])
        with self.assertRaisesRegex(ValueError, "allow_rewording"):
            run(reworded, allow_rewording="yes")

    def test_timeout_is_configurable_and_validated(self):
        suite = {"name": "slow", "endpoint": "http://127.0.0.1:9/ask", "cases": [{"id": "a", "question": "q"}]}
        with patch("fereld.ai_reliability._http_transport", return_value=(200, "{}")) as transport:
            verify_ai_suite(suite, save_history=False)
            verify_ai_suite({**suite, "timeout": 90}, save_history=False)
        self.assertEqual([c.kwargs["timeout"] for c in transport.call_args_list], [15, 90])
        for bad in (0, -1, True, "60", 601):
            with self.assertRaisesRegex(ValueError, "timeout"):
                verify_ai_suite({**suite, "timeout": bad}, save_history=False)


if __name__ == "__main__":
    unittest.main()
