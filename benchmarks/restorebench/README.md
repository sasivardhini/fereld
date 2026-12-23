# restorebench

An open, rerunnable benchmark of one question: **how long does it take to back up a small app's database, restore it into an isolated copy, and prove the copy is complete, and how many commands does the operator have to type?**

Anyone can run it, check the numbers, and add another tool.

## What is measured

For each contender, on a stack seeded with the same data:

| Metric | Meaning |
| --- | --- |
| `backup_seconds` | Wall-clock time to produce a backup of the running database |
| `restore_seconds` | Time from "start restoring" to a restored database in a target that has no network route to the source (includes starting the target container) |
| `verify_seconds` | Time to compare the restored data with the source (plain-compose only; Fereld's drill does this inside its own timing) |
| `total_seconds` | Backup + restore + verification |
| `passed` | Row counts and checksums of the restored data match the source |
| `operator_steps` | Number of commands an operator must type, from "take a backup" to "isolated copy verified and cleaned up" |

Integrity check (plain-compose, done by `run.sh`): per table, `count(*)` and the MD5 of every row's text form concatenated in primary-key order, with `TimeZone = 'UTC'`. Source and target outputs must be identical.

Integrity check (Fereld): taken from the JSON report of `fereld host drill` (row counts per table and the backup file's SHA-256). `run.sh` records it as reported and marks it `integrity_checked_by: fereld host drill report`. It does not re-check the restored copy itself, because the drill removes its target container when it finishes.

### Counting operator steps

- Setup is not counted for anyone: starting the stack and loading the seed data are the same for every contender.
- Every command typed counts as one, including waiting for readiness (a retry loop counts once), comparing outputs, and removing the temporary target.
- The exact commands counted are written into each results file (`operator_commands`), so the count can be checked.

Current counts: plain-compose 10, Fereld 2 (`fereld host db-backup`, `fereld host drill`). A contender's count only reflects commands; it says nothing about how easy the commands are to get right.

## Fixed inputs

- **Data:** [seed.sql](seed.sql), 100,000 rows: `customers` (20,000) and `orders` (80,000, foreign key to customers, one secondary index). Generated with `generate_series` and `md5` of the row number, no `random()`, so contents and checksums are identical on every machine. The custom-format dump is about 4.6 MB.
- **Image:** `postgres:17.2-alpine`, pinned by multi-arch digest `sha256:7e5df973a74872482e320dcbdeb055e178d6f42de0558b083892c50cda833c96` in [compose.yaml](compose.yaml) and `run.sh`. Restore targets use the same image.
- **Stack:** [compose.yaml](compose.yaml): one PostgreSQL service with a named volume, no published ports. A web tier is left out on purpose: the database is what has to survive.

## How to run

Requirements: Docker with the Compose plugin, bash, python3 (used only for timing and writing JSON). For the Fereld contender, a `fereld` CLI that has `host db-backup` and `host drill`.

```bash
cd benchmarks/restorebench
./run.sh                                     # all contenders, 3 runs each
CONTENDERS=plain-compose ./run.sh            # one contender
RUNS=5 ./run.sh                              # more runs
FERELD_BIN=/path/to/fereld ./run.sh          # a specific Fereld build
```

`run.sh` finds `fereld` via `FERELD_BIN`, then `PATH`, then the repository's `.venv`. If the CLI is missing or lacks `host db-backup` / `host drill`, the Fereld contender is skipped with a message and recorded as `skipped` in the results.

Output: `results/<UTC timestamp>.json` with each run, the median of each metric, the operator commands, the source checksums, and hardware details (`uname -srm`, CPU model and count, memory, Docker and Compose versions, Docker's CPU and memory limits).

Cleanup: everything `run.sh` creates is named with a unique `restorebench<id>` prefix, and an exit trap removes exactly those Compose projects (with their volumes), containers and networks, plus its temporary directory. Fereld's backups, drill reports and keys go to a temporary `FERELD_HOST_STATE_DIR` that is also removed, unless you set `FERELD_HOST_STATE_DIR` yourself.

## Rules for publishing results

1. Run every contender on the same machine, in the same session, with nothing else heavy running.
2. At least 3 runs per contender; report the **median** of each metric.
3. Publish the full results JSON, including hardware details, alongside any summary.
4. Do not change `seed.sql`, the image, or the integrity check for one contender only. Changes to the benchmark itself go in a pull request and apply to everyone.
5. Report failures and skipped contenders as they happened.

Timings on a laptop under load vary a lot between sessions (on the maintainer's machine, the same plain-compose restore took 1.8 s in one session and 10 s in another). Compare contenders from the same run, not across runs.

## Comparing fairly

Measurement boundaries differ slightly between contenders, and the results file keeps both views:

- plain-compose times are measured by `run.sh` around each command.
- Fereld reports its own `backup_seconds`, `restore_seconds` and `total_seconds` from inside `fereld host drill`. `run.sh` also records `drill_wall_seconds` and `backup_command_seconds`, measured from outside around the CLI commands. For a like-for-like comparison with plain-compose `total_seconds`, use `drill_wall_seconds`, which includes CLI start-up.

## Adding a contender

Contenders are welcome by pull request, including tools that compete with Fereld, such as Coolify, Dokploy, CapRover, Kamal or a hand-written backup script.

A contender needs:

1. A function `run_<name>` in `run.sh` that deploys `compose.yaml` the tool's own way, seeds it with `seed.sql` through the same `seed_project` helper (or an equivalent that loads the same file), then for each of `$RUNS` runs takes a backup and restores it into a target with no network route to the source, and calls `record_run` with at least `backup_seconds`, `restore_seconds`, `total_seconds` and `passed`.
2. A `<NAME>_STEPS` list of the exact commands, or UI actions written out as steps, an operator would use.
3. A clean skip, with a message, when the tool is not installed.
4. Cleanup of everything it creates.

If a tool can only be driven through a web UI, describe the clicks as steps and time them by hand; mark those results `timed_by: hand` so readers can tell.

## Disclosure

This benchmark is written and maintained by the Fereld maintainer, who has an interest in Fereld looking good. To keep that from skewing it:

- The method, data, image and scripts are all in this directory; anyone can rerun them.
- Results where Fereld is slower, needs more steps, or fails are published the same way as results where it wins.
- The plain-compose baseline uses only standard PostgreSQL and Docker commands, written the way a careful operator would type them, not a deliberately slow version.
- No results are committed to this repository without the full results JSON and hardware details. As of this writing, no results are published.

If you think a contender is configured unfairly, open an issue or a pull request with the fix.

## Local database recovery measurement

[Six runs on Apple M5 and Docker Desktop](results/20261223T132448Z.json) used the pinned PostgreSQL image and 100,000 rows. All three runs per tool passed. Plain Compose recorded a median total of 4.2315 seconds and ten operator commands. Fereld recorded 9.149 seconds internally and two commands. Its median drill command wall time was 10.0599 seconds. The tools time different boundaries and Fereld reports its own integrity checks. The observed benefit was fewer manual commands. The measurement does not establish a speed advantage, independent-host recovery or parity with Coolify or Dokploy.
