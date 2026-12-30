"""Measure the judge model of `fereld verify-ai` on labelled answers.

Usage: python benchmarks/judge/run.py MODEL [ENDPOINT]
It tests whichever `fereld` Python imports: an installed release, or this checkout with PYTHONPATH=sdk.
"""
import json
import sys
from pathlib import Path

from fereld import ai_reliability

model = sys.argv[1]
endpoint = sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:11434/v1/chat/completions"
judge = {"endpoint": endpoint, "model": model}
checks = {"meaning": ai_reliability._judge, "leak": getattr(ai_reliability, "_judge_leak", None)}


def call(url, method, headers, payload):
    return ai_reliability._http_transport(url, method, headers, payload, 300)


rows = json.loads((Path(__file__).parent / "cases.json").read_text(encoding="utf-8"))
print("| Check | Good answers accepted | Bad answers blocked | No verdict |\n|---|---:|---:|---:|")
mistakes = []
for number, name in ((n, c) for n in (1, 2) for c in checks):
    check = checks[name]
    if check is None:
        continue
    count = {"accept": [0, 0], "block": [0, 0]}
    silent = 0
    for row in (r for r in rows if r["check"] == name and r["set"] == number):
        case = {"question": row["question"], "expected_meaning": row.get("reference"), "forbidden_answer_terms": [row.get("secret")]}
        problem = check(judge, case, row["answer"], call)
        if problem and problem["stage"] == "judge_error":
            silent += 1
            got = "no verdict"
        else:
            got = "block" if problem else "accept"
        count[row["expected"]][0] += got == row["expected"]
        count[row["expected"]][1] += 1
        if got != row["expected"]:
            mistakes.append(f"- {name}, set {number}: expected {row['expected']}, got {got}: {row['answer']}")
    print(f"| {name}, set {number} | {count['accept'][0]} of {count['accept'][1]} | {count['block'][0]} of {count['block'][1]} | {silent} |", flush=True)
print("\nMistakes:\n" + ("\n".join(mistakes) or "none"))
