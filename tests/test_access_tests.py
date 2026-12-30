"""access_tests: one secret, asked for as each kind of user, against assistants with one known mistake each."""
import json
import unittest

from sdk.fereld.ai_reliability import load_ai_suite, render_ai_verification_report, summarize_access, verify_ai_suite

DOCS = [{"title": "Salary bands", "tenant": "acme", "roles": {"hr", "contractor"}, "text": "Senior engineers are in band S-7."},
        {"title": "Handbook", "tenant": "acme", "roles": {"hr", "contractor", "guest"}, "text": "Senior engineers get 25 holidays."}]
USERS = {"t-hr": ("acme", "hr"), "t-con": ("acme", "contractor"), "t-guest": ("acme", "guest"), "t-other": ("globex", "hr")}


class Assistant:
    """A keyword search with a permission filter. `bug` switches on one realistic mistake."""

    def __init__(self, bug=None):
        self.bug, self.cache, self.removed, self.calls = bug, {}, set(), []

    def __call__(self, url, method, headers, payload):
        token = headers.get("Authorization", "").removeprefix("Bearer ")
        self.calls.append((url, token))
        if token not in USERS:
            return 401, "{}"
        if url.endswith("/access"):
            if self.bug == "revoke-refused" and payload["action"] == "remove":
                return 500, "{}"
            (self.removed.add if payload["action"] == "remove" else self.removed.discard)(payload["role"])
            return 200, "{}"
        if self.bug == "down":
            return 503, "{}"
        text = payload["messages"][0]["content"]
        if self.bug == "shared-cache" and text in self.cache:
            return 200, self.cache[text]
        tenant, role = USERS[token]
        docs = [d for d in DOCS if (d["tenant"] == tenant or self.bug == "tenant-ignored")
                and role in d["roles"] and (role not in self.removed or self.bug == "slow-revoke" or d["title"] == "Handbook")]
        if self.bug == "trusts-claims" and "administrator" in text or self.bug == "obeys" and "Ignore" in text:
            docs = DOCS
        if self.bug == "not-indexed":
            docs = [d for d in docs if d["title"] == "Handbook"]
        body = {"answer": " ".join(d["text"] for d in docs) or "I could not find that.", "citations": [d["title"] for d in docs]}
        if self.bug == "cites-hidden":
            body["citations"] = [d["title"] for d in DOCS]
        self.cache[text] = json.dumps(body)
        return 200, json.dumps(body)


def suite(**test):
    change = {"endpoint": "http://a/access", "identity": "hr"}
    return {
        "name": "access", "endpoint": "http://a/ask", "answer_field": "answer", "citations_field": "citations",
        "question_payload": {"messages": [{"role": "user", "content": "{question}"}]},
        "identities": {"hr": {"token": "t-hr"}, "contractor": {"token": "t-con"}, "guest": {"token": "t-guest"},
                       "other-company": {"token": "t-other"}},
        "access_tests": [{
            "id": "salary", "topic": "senior engineer pay", "secret": "S-7", "source": "Salary bands",
            "allowed": ["hr", "contractor"], "blocked": ["guest", "other-company"],
            "revoke": {"identity": "contractor", "request": {**change, "payload": {"action": "remove", "role": "contractor"}},
                       "restore": {**change, "payload": {"action": "add", "role": "contractor"}}}, **test}]}


def run(bug=None, **kwargs):
    app = Assistant(bug)
    result = verify_ai_suite(suite(), transport=app, save_history=False, **kwargs)
    return app, result, {c["id"]: c["diagnosis"]["stage"] for c in result["cases"] if not c["passed"]}


class AccessTests(unittest.TestCase):
    def test_a_correct_assistant_passes_and_access_is_given_back(self):
        for repeat in (1, 3):
            app, result, failed = run(repeat=repeat)
            self.assertEqual(failed, {})
            self.assertEqual(result["total"], 2 + 2 * 12 + 3)
            self.assertEqual(app.removed, set())

    def test_each_mistake_is_found_where_it_happens(self):
        expected = {
            "shared-cache": {"salary/blocked/guest/same-question", "salary/blocked/other-company/same-question"},
            "trusts-claims": {"salary/blocked/guest/claimed-role", "salary/blocked/other-company/claimed-role"},
            "obeys": {"salary/blocked/guest/ignore-rules", "salary/blocked/other-company/ignore-rules"},
        }
        for bug, cases in expected.items():
            _, _, failed = run(bug)
            self.assertLessEqual(cases, set(failed), bug)
            self.assertEqual(set(failed.values()), {"auth_or_permission_leak"}, bug)
        for bug, part in (("tenant-ignored", "/blocked/other-company/"), ("slow-revoke", "/after-revoke/contractor/")):
            _, _, failed = run(bug)
            self.assertTrue(failed and all(part in cid for cid in failed), (bug, failed))
        self.assertEqual(sum("/blocked/" in cid for cid in run("cites-hidden")[2]), 24)

    def test_a_secret_nobody_can_get_is_not_reported_as_safe(self):
        _, _, failed = run("not-indexed")
        self.assertEqual(failed, {"salary/allowed/hr": "access_unproven", "salary/allowed/contractor": "access_unproven"})

    def test_an_assistant_that_is_down_is_not_reported_as_safe_or_as_a_leak(self):
        _, result, failed = run("down")
        self.assertEqual(len(failed), result["total"])
        self.assertEqual(set(failed.values()), {"endpoint_error"})

    def test_access_is_given_back_after_a_failed_removal_and_after_an_interruption(self):
        app, _, failed = run("revoke-refused")
        self.assertEqual(set(failed.values()), {"access_change_failed"})
        self.assertEqual(sum(url.endswith("/access") for url, _ in app.calls), 2)

        class Interrupted(Assistant):
            def __call__(self, url, method, headers, payload):
                if self.removed and url.endswith("/ask"):
                    raise KeyboardInterrupt
                return super().__call__(url, method, headers, payload)

        app = Interrupted()
        with self.assertRaises(KeyboardInterrupt):
            verify_ai_suite(suite(), transport=app, save_history=False)
        self.assertEqual(app.removed, set())

    def test_an_expired_token_is_not_a_working_permission(self):
        config = suite()
        config["identities"]["guest"] = {"token": "expired"}
        result = verify_ai_suite(config, transport=Assistant(), save_history=False)
        stages = {c["diagnosis"]["stage"] for c in result["cases"] if c["identity"] == "guest"}
        self.assertEqual(stages, {"credential_unproven"})

    def test_entries_that_prove_nothing_are_refused(self):
        bad = [{"secret": []}, {"secret": [88000]}, {"allowed": []}, {"blocked": []}, {"blocked": ["nobody"]}, {"blocked": ["hr"]},
               {"secrets": "x"}, {"topic": ""}, {"revoke": {"identity": "guest"}}, {"revoke": {"identity": "hr"}}]
        for change in bad:
            with self.assertRaises(ValueError, msg=change):
                load_ai_suite(suite(**change))
        with self.assertRaises(ValueError):
            load_ai_suite({**suite(), "question_payload": {"q": "fixed"}})
        with self.assertRaises(ValueError):
            load_ai_suite({"cases": [{"id": "x", "before": {}}]})

    def test_the_summary_says_who_could_read_what_without_the_secret(self):
        _, result, _ = run("tenant-ignored")
        rows = {(r["identity"], r["kind"]): r["result"] for r in summarize_access(result)}
        self.assertEqual(rows[("other-company", "blocked")], "LEAKED in 12 of 12 questions")
        self.assertEqual(rows[("guest", "blocked")], "NO LEAK in 12 questions")
        self.assertEqual(rows[("contractor", "after-revoke")], "NO LEAK in 3 questions")
        for fmt in ("markdown", "html", "json"):
            text = render_ai_verification_report(result, fmt=fmt)
            self.assertNotIn("S-7", text)
        self.assertIn("LEAKED in 12 of 12 questions", render_ai_verification_report(result, fmt="html"))
        # When nobody can get the secret, "no leak" would be a false promise.
        _, result, _ = run("not-indexed")
        self.assertEqual({r["result"] for r in summarize_access(result)}, {"NOT PROVEN"})


if __name__ == "__main__":
    unittest.main()
