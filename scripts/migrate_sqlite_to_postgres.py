"""Offline SQLite-to-PostgreSQL migration into an EMPTY database.

Use only with stopped control plane/workers and a verified SQLite backup.
The target URL comes from OPENMODAL_DATABASE_URL, never a command-line option.
"""
import argparse
from contextlib import closing
from pathlib import Path
import sqlite3

from psycopg import sql

from control_plane import config
from control_plane.database import get_db, _initialize_schema, _begin_serialized_write


# Fixed allowlist ordered by declared foreign keys. Unknown tables are
# rejected rather than silently lost. This tool targets the current schema.
TABLES = (
    "organizations", "api_keys", "billing_wallets", "billing_transactions",
    "tasks", "web_endpoints", "cron_jobs", "kv_stores", "queues", "secrets",
    "compute_telemetry", "workflows", "workflow_steps", "artifacts",
    "artifact_blobs", "ha_cluster_nodes", "registered_llms", "sandboxes",
    "lora_adapters", "custom_domains", "acme_challenges", "volumes",
)
V2_SCHEMA_TABLES = frozenset({
    "schema_migrations", "agent_workspaces", "api_key_metadata", "app_deployments",
    "app_volumes", "approval_gates", "audit_logs", "backup_history",
    "cloud_provision_jobs", "dag_workflow_runs", "dag_workflow_steps",
    "dead_letter_tasks", "environments", "gpu_devices", "hosted_apps",
    "managed_services", "org_budgets", "org_quotas", "payment_bindings",
    "project_cost_allocation", "projects", "replica_messages", "scheduler_leases",
    "service_accounts", "task_attempts", "task_outbox", "token_usage_logs",
    "webhook_deliveries", "worker_enrollment_tokens", "worker_identities",
    "workers_state",
})
IDENTITY_TABLES = ("queues", "compute_telemetry", "workflow_steps", "billing_transactions")


def migrate(source_path: Path) -> dict:
    if config.database_backend() != "postgresql":
        raise ValueError("Set OPENMODAL_DATABASE_URL to the empty PostgreSQL target")
    source_path = source_path.expanduser().resolve(strict=True)
    if not source_path.is_file():
        raise ValueError("Source must be an existing SQLite database file")

    counts = {}
    with closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True)) as source:
        source.row_factory = sqlite3.Row
        source.execute("BEGIN")
        if [row[0] for row in source.execute("PRAGMA integrity_check")] != ["ok"]:
            raise ValueError("Source database integrity check failed")
        source_tables = {
            row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        }
        allowed_tables = set(TABLES) | set(V2_SCHEMA_TABLES)
        if not set(TABLES).issubset(source_tables) or not source_tables.issubset(allowed_tables):
            raise ValueError("Source tables do not match the current OpenModal schema; upgrade a backup first")
        with closing(get_db()) as target, target:
            # Uses the same transaction lock as schema initialization.
            _begin_serialized_write(target, 761001)
            existing = target.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()").fetchall()
            if existing:
                raise ValueError("Target schema is not empty; refusing to overwrite data")
            _initialize_schema(target)
            # Replace only the seed records in the transaction we just created.
            for table in ("billing_wallets", "api_keys", "organizations"):
                target.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier(table)))
            for table in TABLES:
                columns = [row["name"] for row in source.execute(f'PRAGMA table_info("{table}")')]
                target_columns = {
                    row["column_name"] for row in target.execute(
                        "SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=?", (table,)
                    )
                }
                if set(columns) != target_columns:
                    raise ValueError(f"Source columns do not match current schema for {table}")
                query = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                    sql.Identifier(table),
                    sql.SQL(", ").join(map(sql.Identifier, columns)),
                    sql.SQL(", ").join(sql.Placeholder() for _ in columns),
                )
                rows = source.execute(f'SELECT * FROM "{table}"')
                total = 0
                with target.cursor() as cursor:
                    while batch := rows.fetchmany(500):
                        cursor.executemany(query, [tuple(row[col] for col in columns) for row in batch])
                        total += len(batch)
                actual = target.execute(sql.SQL("SELECT COUNT(*) AS n FROM {}").format(sql.Identifier(table))).fetchone()["n"]
                if total != actual:
                    raise RuntimeError(f"Row count mismatch for {table}")
                counts[table] = total
            # Explicit IDs must not collide with subsequent identity inserts.
            for table in IDENTITY_TABLES:
                maximum = target.execute(sql.SQL("SELECT MAX(id) AS n FROM {}").format(sql.Identifier(table))).fetchone()["n"]
                target.execute("SELECT setval(pg_get_serial_sequence(?, 'id'), ?, ?)", (table, maximum or 1, maximum is not None))
            # No automatic retry or truncation. The context commits only after
            # every table and identity sequence has been checked.
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--confirm-offline", action="store_true", required=True, help="Confirm all source/target services are stopped and a verified backup exists")
    args = parser.parse_args()
    counts = migrate(args.source)
    print(f"Migration committed: {sum(counts.values())} rows across {len(counts)} tables.")
    for table, count in counts.items():
        print(f"{table}: {count}")


if __name__ == "__main__":
    main()
