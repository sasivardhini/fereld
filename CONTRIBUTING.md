# Contributing

Thanks for taking a look. Fereld is an early project, so issues that describe a real problem you hit are as useful as code.

## Setup

```bash
git clone https://github.com/sasivardhini/fereld.git
cd fereld
./install.sh            # creates .venv and installs the control plane, worker and SDK
source .venv/bin/activate
./fereld_up.sh       # control plane and one local worker on http://127.0.0.1:8080
./fereld_down.sh     # stop them
```

You need Python 3.10 or newer and a running Docker daemon.

## Tests

Fast tests that need no external services:

```bash
python -m unittest tests.test_security_and_worker tests.test_platform_features -v
```

The full suite, as CI runs it, needs a disposable PostgreSQL database and Docker:

```bash
FERELD_TEST_POSTGRES_URL=postgresql://user:pass@localhost:5432/fereld_test \
FERELD_POSTGRES_TEST_URL=postgresql://user:pass@localhost:5432/fereld_test \
FERELD_REQUIRE_POSTGRES=1 \
python -m unittest discover -s tests -v
```

Lint with `ruff check control_plane scripts sdk/fereld`.

## Pull requests

- Keep each pull request to one change, and explain the problem it solves.
- Add or update a test that fails without your change.
- CI must pass before a pull request is merged.

## Using AI tools

Using AI assistants is fine; much of this project was written with them. You are responsible for what you submit: read it, run it, and be able to explain it in review. Say in the pull request if a large part was generated. Pull requests that look unreviewed by their author will be closed.
