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
Checks compare text, status codes and sources. They do not judge whether a differently worded answer means the same thing.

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
