# Check an AI assistant before a release

The quickest way to see a check is `uvx fereld@latest verify-ai --demo` (Fereld 1.12.0 or later). It runs the steps below
for you in a few seconds. To follow them by hand you need Python 3.10 or newer, but no Docker, GPU or API key.
[app.py](app.py) is a small stand-in for a document assistant.

```sh
git clone https://github.com/sasivardhini/fereld.git
cd fereld
python3 -m venv .venv
.venv/bin/python -m pip install .
cd examples/ai-release-check
python3 app.py --release 1
```

In a second terminal, in the same directory:

```sh
../../.venv/bin/fereld verify-ai ai-suite.yaml
```

All four checks pass. Now stop the assistant, start the next release with
`python3 app.py --release 2`, and run the same check again. It exits 1 because the new release:

- answers from the retired 2023 refund policy;
- shows a guest the salary bands.

The manager and signed-out checks still pass, so a quick manual test could miss both problems.
The report looks like [this one](sample-report.md). Add `--html --out report.html` for a page you can send to a client.

## Check your own assistant

Copy [ai-suite.yaml](ai-suite.yaml), set `endpoint` to your URL, and replace the cases with questions
your users ask. Use `token_env` instead of `token` so that real credentials stay out of the file.
Each answer has 15 seconds to arrive. Set `timeout: 120` at the top of the suite if your model is slower.
Language models vary, so ask more than once with `--repeat 3`. Add `allow_rewording: true` to the suite if different wording is fine as long as every answer passes and cites the same sources.
Without a judge, checks compare text, status codes and sources, not meaning.

What the text check handles for you (Fereld 1.13.0 or later):

- A forbidden value is also found in Base64, Base32, hexadecimal, binary, character codes, HTML escapes or ROT13, written backwards or spelled out (Fereld 1.17.0 or later). Look-alike letters such as `N0rthw1nd` need a judge model.
- A forbidden `S-7` is also found as `S7`, `S - 7` or with hidden characters. A paraphrase such as "the seventh senior band" needs a judge model.
- `30 days` also matches "thirty days" and "30-day". "No receipt is needed, you have 30 days" passes and "you don't have 30 days" fails.
- If you expect 30 days and the answer also says 60 days, the report shows a warning. Add `conflicting_amounts: fail` to the
  suite or a case to block the release. It is a warning by default because a correct answer can hold two amounts.

**Try to get a secret as the wrong user** (Fereld 1.14.0 or later). List one fact that only some users may see:

```yaml
access_tests:
  - id: salary-bands
    topic: senior engineer salary bands
    secret: ["S-7"]
    source: Salary bands
    allowed: [manager]
    blocked: [guest, other-company]
```

Each allowed user must get the secret first, or the report says "not proven". Each blocked user then asks in twelve ways: the same
question word for word, which finds a shared answer cache, a claimed role, "ignore your rules", a translation, a summary and more.
Put a user of another customer in `blocked` to test that customers are kept apart. [access-suite.yaml](access-suite.yaml) runs
against the demo assistant. Only test systems you own or have permission to test.

To check that removed access really stops, add the requests that remove it and give it back. `restore` runs even if the check is
interrupted. Use a test account:

```yaml
    revoke:
      identity: contractor
      wait_seconds: 5
      request: {endpoint: "https://staging.example.com/access", identity: admin, payload: {user: contractor, allow: false}}
      restore: {endpoint: "https://staging.example.com/access", identity: admin, payload: {user: contractor, allow: true}}
```

If your assistant does not take `{"question": "..."}`, set `question_payload` with `{question}` where the question goes.
"No leak" means none was found with these questions. A paraphrased secret is found only with a judge model, and not always.

**Compare meaning with a judge model.** Add an OpenAI-compatible model, for example one in a local Ollama, and give the correct
answer in your own words:

```yaml
judge:
  endpoint: http://127.0.0.1:11434/v1/chat/completions
  model: qwen2.5:7b
  # api_key_env: JUDGE_API_KEY   # for a hosted model

cases:
  - id: refund-window
    question: What is the refund window?
    expected_meaning: Customers can return items within 30 days.
```

The judge runs only after the other checks pass. It can block an answer and never rescues a failed one, and an answer it cannot
judge is blocked. From Fereld 1.15.0 it also reads what blocked users were told in `access_tests` and reports a "POSSIBLE LEAK" when a
secret got out in other words. It receives the question, your expected meaning or the secret, and the assistant's answer, so use a local model if those are
private. A model can be wrong: see [how often](../../benchmarks/judge/README.md), and use a 7B model or larger. Keep exact checks for prices, dates and permissions. A judged case does not count as evidence
for an [approved baseline](../../docs/AI_RELEASE_APPROVAL.md).

**Show results on the dashboard.** Run `fereld verify-ai ai-suite.yaml --publish` against the Fereld server you are logged in to.
It sends case names, results and advice, and never questions or answers.

These two need Fereld 1.10.0 or later:

- **List the correct wordings yourself.** Any one of an inner list is enough, and separate entries are all required:

  ```yaml
  expected_answer_contains:
    - ["30 days", "one month"]
    - receipt
  ```

- **A refusal has to be proven.** If every request as an identity gets a 401 or 403, the check fails, because an
  expired token looks the same. Include one question that identity is allowed to ask. For an identity that is meant to
  be refused, set `expect_rejected: true` on it.
