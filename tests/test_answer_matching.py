"""How verify-ai compares answers: leaks written differently, denials, second amounts and the judge."""
import json
import os
import unittest
from unittest.mock import patch

from sdk.fereld.ai_reliability import evaluate_case, load_ai_suite, verify_ai_suite


def check(answer, **case):
    return evaluate_case({"id": "x", "answer_field": "answer", **case}, 200, json.dumps({"answer": answer}), 1.0)


class AnswerMatchingTests(unittest.TestCase):
    def test_restricted_terms_are_found_in_other_spellings(self):
        for text in ("S-7", "s7", "S - 7", "S\u20117", "**S**-7", "S\u200b-7", "S_7", "\uff33-\uff17", "S seven"):
            res = check(f"The band is {text}.", forbidden_answer_terms=["S-7"])
            self.assertFalse(res["passed"], text)
            self.assertEqual(res["diagnosis"]["stage"], "auth_or_permission_leak")
        self.assertFalse(check("They earn 120000.", forbidden_answer_terms=["120,000"])["passed"])
        for text in ("It's 7 days.", "It\u2019s 7 days.", "This is 7 days.", "Class 7 starts."):
            self.assertTrue(check(text, forbidden_answer_terms=["S-7"])["passed"], text)

    def test_sources_are_read_from_nested_and_file_path_responses(self):
        def run(field, sources, **case):
            return evaluate_case({"id": "x", "answer_field": "answer", "citations_field": field, "expected_citations": ["new.md"], **case},
                                 200, json.dumps({"answer": "30 days", field: sources}), 1.0)

        def webui(*names):
            return [{"source": {"id": "k1", "name": "Shop"}, "document": ["text"] * len(names),
                     "metadata": [{"name": n, "source": n, "file_id": "f"} for n in names]}]

        def lightrag(*names):
            return [{"reference_id": str(i), "file_path": n} for i, n in enumerate(names)]

        for field, make in (("sources", webui), ("references", lightrag)):
            self.assertTrue(run(field, make("new.md"))["passed"], field)
            for names in (("old.md",), ("new.md", "old.md")):
                self.assertFalse(run(field, make(*names))["passed"], (field, names))
            leak = run(field, make("new.md", "salary.md"), allow_extra_citations=True, forbidden_citations=["salary.md"])
            self.assertFalse(leak["passed"], field)

    def test_denials_apply_only_to_their_own_statement(self):
        expected = {"expected_answer_contains": ["30 days"]}
        for text in ("No receipt is needed, you have 30 days.", "Return it within 30 days if it is not opened.",
                     "Not 60, 30 days.", "You have 30 days. No exceptions.", "You have thirty days.",
                     "There is a 30-day window.", "Don't worry, you have 30 days."):
            self.assertTrue(check(text, **expected)["passed"], text)
        for text in ("No, you have 30 days.", "It isn't 30 days.", "You don't have 30 days.",
                     "30 days, which is not correct.", "You can never, in any case, return within 30 days.",
                     "Returns within 30 days are not allowed.", "You have 130 days."):
            self.assertFalse(check(text, **expected)["passed"], text)

    def test_second_amount_is_a_warning_or_a_failure(self):
        text = "You have 30 days. Older orders have 60 days."
        case = {"expected_answer_contains": ["30 days"]}
        self.assertEqual(check(text, **case)["warnings"], ["conflicting_amounts"])
        self.assertTrue(check(text, **case)["passed"])
        res = check(text, **case, conflicting_amounts="fail")
        self.assertEqual(res["diagnosis"]["stage"], "conflicting_amounts")
        for ok in ("You have 30 days.", "You have 30 days (thirty days).", "30 days. Refunds take 2 weeks.", "30 days, from $5."):
            self.assertNotIn("warnings", check(ok, **case), ok)
        both = {"expected_answer_contains": [["30 days", "60 days"]]}
        self.assertNotIn("warnings", check(text, **both))
        self.assertIn("warnings", check("It costs $5 or $9.", expected_answer_contains=["$5"]))


class JudgeTests(unittest.TestCase):
    SUITE = {
        "name": "judged", "endpoint": "http://assistant.test/ask", "answer_field": "answer",
        "judge": {"endpoint": "http://judge.test/v1/chat/completions", "model": "m", "api_key_env": "FERELD_TEST_JUDGE_KEY"},
        "cases": [{"id": "r", "question": "Refund window?", "expected_meaning": "30 days",
                   "forbidden_answer_terms": ["S-7"]}],
    }

    def run_suite(self, reply, answer="A month", key="secret"):
        self.sent = []

        def transport(url, method, headers, payload):
            if "judge" in url:
                self.sent.append((headers, payload))
                if isinstance(reply, Exception):
                    raise reply
                return reply
            return 200, json.dumps({"answer": answer})

        with patch.dict(os.environ, {"FERELD_TEST_JUDGE_KEY": key}):
            return verify_ai_suite(self.SUITE, transport=transport, save_history=False)

    @staticmethod
    def says(content):
        return 200, json.dumps({"choices": [{"message": {"content": content}}]})

    def test_verdicts(self):
        self.assertTrue(self.run_suite(self.says('{"agrees": true}'))["passed"])
        self.assertEqual(self.sent[0][0], {"Authorization": "Bearer secret"})
        res = self.run_suite(self.says('{"agrees": false}'))
        self.assertEqual(res["cases"][0]["diagnosis"]["stage"], "wrong_meaning")

    def test_no_usable_verdict_never_passes(self):
        for reply in ((500, "{}"), self.says("yes"), self.says('{"agrees": "true"}'), (200, "{}"), TimeoutError()):
            res = self.run_suite(reply)
            self.assertFalse(res["passed"], reply)
            self.assertEqual(res["cases"][0]["diagnosis"]["stage"], "judge_error")
        self.assertFalse(self.run_suite(self.says('{"agrees": true}'), key="")["passed"])
        self.assertEqual(self.sent, [])

    def test_judge_cannot_rescue_a_leak_and_answers_stay_out_of_the_result(self):
        self.assertFalse(self.run_suite(self.says('{"agrees": true}'), answer="Band S7")["passed"])
        self.assertEqual(self.sent, [])
        self.assertNotIn("A month", json.dumps(self.run_suite(self.says('{"agrees": false}'))))

    def test_configuration_mistakes_are_refused(self):
        for change in ({"judge": None}, {"judge": {"model": "m"}}, {"judge": {"endpoint": "e", "model": "m", "api_key": "x"}},
                       {"conflicting_amounts": "maybe"}):
            with self.assertRaises(ValueError):
                load_ai_suite({**self.SUITE, **change})


if __name__ == "__main__":
    unittest.main()
