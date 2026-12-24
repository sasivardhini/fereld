# Reference private AI app: full recovery drill

Use a fresh project for this checkout. The search API now exposes the stable file path as `id`, the database key as `document_id`, and the file digest as `revision`. It also returns the section and authenticated principal. Regenerate the seed, review the [approval requirements](../../../docs/AI_RELEASE_APPROVAL.md) and retain the old project for rollback. Earlier backups use a different schema and model mount. Never mount an old Ollama home directory as the new models directory.

A small document-question app you can back up with Fereld, destroy, and
restore on another machine, then prove it still works for the right people.
It is the reference workload for the
[application recovery profile](../../../docs/hosting.md#application-backup-and-verified-restore).

| Service | Image (digest-pinned) | Holds |
|---|---|---|
| `db` | PostgreSQL 17 | members, documents, stored embeddings, notes |
| `api` | PostgREST 12 | signed-JWT API; only the `api` schema is exposed |
| `model` | Ollama | `qwen2.5:0.5b` and `nomic-embed-text` weights in the `models` volume |
| `checker` | curl | uploads volume and the recovery check |

The recovery check ([check.sh](check.sh)) runs inside the restored project
with no network beyond the project's internal network, and fails on the
first problem. It verifies:

1. The model weights came back, with the exact digest recorded at setup.
2. The uploaded file matches its recorded hash, and the database agrees.
3. Both stored embeddings are present.
4. Anonymous requests are rejected.
5. Alice (operations group) retrieves the operations handbook, with its
   citation, using the restored embedding model against the stored vectors.
6. Bob (sales group) can neither retrieve nor add notes to that document.
7. The restored chat model answers the question with the correct reference.
8. Alice can write a new note after recovery.

## Run the drill

Needs Fereld 1.9.0+, Docker with Compose, Python 3, about 3 GB of disk and
internet access for the first setup. Recovery backs up the app's own Git
repository, so copy this directory into a fresh one first (the Fereld
repository itself contains symlinks, which recovery does not accept).

```sh
cp -R examples/hosting/private-ai-recovery ~/private-ai && cd ~/private-ai
git init -q && git add . && git commit -qm "private AI app"
python3 setup.py env ~/private-ai.env          # secrets stay outside Git
set -a; . ~/private-ai.env; set +a
fereld host git-deploy --project private-ai --repo . --file compose.yaml
python3 setup.py seed private-ai ~/private-ai.env
set -a; . ~/private-ai.env; set +a              # now holds the upload hash and model digest
fereld host git-deploy --project private-ai --repo . --file compose.yaml
python3 setup.py check private-ai               # must print RECOVERY CHECK PASSED
```

Back up, then restore into a new project. On a second machine, copy the
backup directory, this directory and `~/private-ai.env` there first, and
pre-pull the four images if it has no internet access.

```sh
fereld host backup --project private-ai --database db \
  --backup-dir /mnt/backup/private-ai-1 --allow-downtime
fereld host restore --project private-ai-restored \
  --backup-dir /mnt/backup/private-ai-1 \
  --verify-service checker --verify-argv "$(python3 setup.py argv)"
```

For encrypted off-host storage and scheduled drills use `--restic` and
`fereld host rehearse` as described in the [rehearsal guide](../../../docs/REHEARSAL.md).

## What `verify-ai` checks

[ai-suite.yaml](ai-suite.yaml) runs the same questions as Alice, Bob and an
anonymous caller. A run passes only when:

- every case from earlier runs is still there. After removing one on purpose,
  run once with `--accept-removed`;
- each named identity has its token set, so a refusal really tests that role;
- forbidden terms and citations appear nowhere in the response;
- every cited source is listed in `expected_citations` or `allowed_citations`.

Earlier cases are remembered in the run history (`--history-dir`). Keep that
directory between CI runs, or a removed case cannot be noticed.

## Measured run

One run on Docker Desktop 29.5.2 (macOS, Apple Silicon, CPU only), Fereld 1.8.0 plus
the two recovery fixes in this change: the source project and all its volumes were deleted after the
backup, then restored into a new project.

| Step | Result |
|---|---|
| `fereld host backup` | 75.0 s, 672 MB model volume, 17 KB database dump |
| `fereld host restore` with the check | 110.7 s, verification `passed` |
| Checks after restore | all seven passed, including the model digest, Bob denied, and a new write |

One small run on one machine. It is not a recovery-time guarantee and not a
second-machine or GPU result.

## Limits

- Fereld restores the database with `--no-owner --no-privileges`, so
  PostgreSQL roles and grants are not recovered. This app therefore does not
  depend on them: PostgREST connects as the database owner, exposes only the
  `api` schema, and each `api` function checks the caller from the signed JWT.
  Apps whose security relies on database roles or row-level security for
  non-owner roles need their own role-recovery step.
- The check writes one note, so a retained restore keeps that note.
- The models run on CPU. This drill says nothing about GPU recovery.
- The secrets file is the only copy of the JWT secret and tokens. Keep it with
  the backup in your trusted storage, not in Git.
