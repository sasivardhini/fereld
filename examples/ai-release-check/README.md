# Check an AI assistant before a release

A two-minute demo of `fereld verify-ai`. It needs [uv](https://docs.astral.sh/uv/) and Python 3,
but no Docker, GPU or API key. [app.py](app.py) is a small stand-in for a document assistant.

```sh
git clone https://github.com/sasivardhini/fereld.git
cd fereld/examples/ai-release-check
python3 app.py --release 1
```

In a second terminal, in the same directory:

```sh
uvx fereld@1.9.0 verify-ai ai-suite.yaml
```

All four checks pass. Now stop the assistant, start the next release with
`python3 app.py --release 2`, and run the same check again. It exits 1 because the new release:

- answers from the retired 2023 refund policy;
- shows a guest the salary bands.

The manager and signed-out checks still pass, so a quick manual test could miss both problems.
Add `--html --out report.html` for a report you can send to a client.

## Check your own assistant

Copy [ai-suite.yaml](ai-suite.yaml), set `endpoint` to your URL, and replace the cases with questions
your users ask. Use `token_env` instead of `token` so that real credentials stay out of the file.
Checks compare text, status codes and sources. They do not judge whether a differently worded answer means the same thing.
