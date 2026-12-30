# fereld-verify

The `fereld verify-ai` release check on its own. It installs PyYAML and nothing else, so it suits a CI job that does not
need the rest of Fereld.

It has [its own repository](https://github.com/sasivardhini/fereld-verify), with a shorter guide. It is not on PyPI yet:

```sh
pip install "git+https://github.com/sasivardhini/fereld-verify"
fereld-verify --demo          # blocks a bad release of a built-in assistant
fereld-verify ai-suite.yaml   # checks yours
```

The options and suite format are the same as `fereld verify-ai`. For `--publish`, set `FERELD_CONTROL_PLANE_URL` and
`FERELD_API_KEY`. Start with the
[demo](https://github.com/sasivardhini/fereld/tree/main/examples/ai-release-check).

## GitHub Action

```yaml
permissions:
  contents: read

jobs:
  assistant:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: sasivardhini/fereld-verify@main  # pin a commit SHA in real use
        with:
          suite: ai-suite.yaml
          report: assistant-report.html
        env:
          ASSISTANT_URL: https://staging.example.com/ask
          GUEST_TOKEN: ${{ secrets.GUEST_TOKEN }}
```

The job fails when a check fails. The suite reads tokens from the environment through `token_env`, so they never appear
in the file. The report is written even when a check fails; add an upload step with `if: always()` to keep it.

| Input | Meaning |
| --- | --- |
| `suite` | Path to the suite file. Required. |
| `baseline` | An approved baseline the suite must match. |
| `release` | Release name shown in the report. Defaults to the commit SHA. |
| `report` | Where to write an HTML report. Without it, the report is printed to the job summary. |

## Source layout

The modules here are links to `sdk/fereld/`, so the package and the main CLI always run the same code. On Windows,
clone with `git config --global core.symlinks true`.
