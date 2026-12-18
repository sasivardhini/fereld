# Security advisories

Dependency and base-image audit, run 2026-12-18 on branch `qual/audit`.

## How the audit was run

| Scope | Command | Result |
| --- | --- | --- |
| Control plane deps | `pip-audit 2.10.1 -r control_plane/requirements.txt` (resolves latest allowed versions) | No known vulnerabilities |
| Worker deps | `pip-audit -r agent/requirements.txt` | No known vulnerabilities |
| Dependency floors | `pip-audit --no-deps` on the lowest version each `>=` floor allows | `pydantic==2.0.0` (PYSEC-2026-1812, fixed 2.4.0) |
| Transitive floors | `pip-audit --no-deps` on the oldest versions our direct deps still accept | `starlette 0.36.3`, `h11 0.14.0`, `anyio 3.7.1`, `urllib3 2.0.0`, `idna 3.4`, `certifi 2023.7.22` all have advisories |
| Development venv | `pip-audit --path <venv site-packages>` | Only `pip 23.0.1` and `setuptools 79.0.1` (tooling, not shipped) |
| TypeScript SDK | `npm audit --omit=dev` in `sdk-ts/` | 0 vulnerabilities |
| Dashboard | `npm audit --omit=dev` in `dashboard-ui/` | 0 vulnerabilities |
| Built control-plane image | `pip freeze` inside the built image, then `pip-audit --no-deps` | No vulnerable runtime packages. The base image's `pip 24.0` and `setuptools 79.0.1` have advisories |

## Fixed

| Item | Advisory | Change |
| --- | --- | --- |
| `pydantic` floor | PYSEC-2026-1812 | `pydantic>=2.0.0` raised to `>=2.4.0` |
| `starlette` (through FastAPI, which only requires `>=0.46.0`) | PYSEC-2026-161, -1941, -1943, -2280, -2281, -248, -249 | Explicit floor `starlette>=1.3.1` |
| `h11` (through uvicorn, which requires `>=0.8`) | PYSEC-2026-348 | Floor `h11>=0.16.0` |
| `anyio` | PYSEC-2026-4024, -4025 | Floor `anyio>=4.14.2` |
| `urllib3` (through requests) | PYSEC-2023-192, -212, PYSEC-2026-141, -1994..-1999, -4175, -4177 | Floor `urllib3>=2.8.0` |
| `idna` | PYSEC-2024-60, PYSEC-2026-215 | Floor `idna>=3.15` |
| `certifi` | PYSEC-2024-230, PYSEC-2026-4320 | Floor `certifi>=2026.10.18` |
| Docker base image `python:3.10-slim` | CPython 3.10 reached end of life in October 2026 and gets no more security fixes (last image built 2026-10-06) | `deploy/docker/Dockerfile.control-plane` and `Dockerfile.worker` now use `python:3.11-slim`, a version CI already tests (Debian 13 trixie, Python 3.11.18) |
| `pip 24.0` / `setuptools 79.0.1` in the base image | PYSEC-2023-228, PYSEC-2026-1795, -1796, -2875, -2876, -196, -3721 (pip); PYSEC-2026-3447, GHSA-xmj3-9gf7-h52w (setuptools) | Dockerfiles upgrade to `pip>=26.2`, `setuptools>=84.1.0` before installing Fereld; build requirement raised to `setuptools>=84.1.0` |

The floors were checked with the test suite on the development venv, whose installed versions already satisfy them. Both images were built. The control-plane image answered `GET /health/ready` with 200, and the worker image imported `fereld_agent.worker`.

## Not fixed

| Item | Why |
| --- | --- |
| `pip 23.0.1` / `setuptools 79.0.1` in a contributor's local `.venv` | These come from the local environment, not from Fereld. Run `pip install -U pip setuptools` |
| Debian OS packages in `python:3.11-slim` | Not scanned: `docker scout` needs a Docker Hub login, and neither `trivy` nor `grype` is installed. Run `docker scout cves` or `trivy image` in CI |
| Base images pinned by tag, not by digest | Pinning by digest stops automatic security rebuilds unless something like Dependabot bumps it. Left as a release-process decision |
| `tests/fixtures/compose/live_stack/app/Dockerfile` (`python:3.10-slim`) | Test fixture only, never shipped. `tests/test_compose_import_live.py` expects that cached image |
