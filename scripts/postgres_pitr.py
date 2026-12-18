"""PostgreSQL Point-In-Time Recovery (PITR) configuration builder and WAL archive validator."""
from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
from typing import Dict


def build_pitr_recovery_config(
    *,
    wal_archive_dir: str,
    target_time_iso: str,
    target_action: str = "promote",
) -> str:
    """Build postgresql.auto.conf / recovery settings for PITR."""
    if not wal_archive_dir or not wal_archive_dir.strip():
        raise ValueError("wal_archive_dir is required")
    if target_action not in ("promote", "pause", "shutdown"):
        raise ValueError(f"Unsupported recovery_target_action: {target_action!r}")
    # Validate ISO-8601 timestamp
    datetime.fromisoformat(target_time_iso.replace("Z", "+00:00"))
    archive = Path(wal_archive_dir).expanduser()
    return (
        f"restore_command = 'cp {archive}/%f %p'\n"
        f"recovery_target_time = '{target_time_iso}'\n"
        f"recovery_target_action = '{target_action}'\n"
    )


def prepare_pitr_data_dir(
    data_dir: str,
    *,
    wal_archive_dir: str,
    target_time_iso: str,
    target_action: str = "promote",
) -> Dict[str, str]:
    """Write recovery.signal and append PITR settings into postgresql.auto.conf."""
    pgdata = Path(data_dir).expanduser().resolve()
    if not pgdata.is_dir():
        raise FileNotFoundError(f"PostgreSQL data directory not found: {pgdata}")
    archive = Path(wal_archive_dir).expanduser().resolve()
    if not archive.is_dir():
        raise FileNotFoundError(f"WAL archive directory not found: {archive}")

    cfg = build_pitr_recovery_config(
        wal_archive_dir=str(archive),
        target_time_iso=target_time_iso,
        target_action=target_action,
    )
    signal_file = pgdata / "recovery.signal"
    signal_file.touch()
    auto_conf = pgdata / "postgresql.auto.conf"
    with auto_conf.open("a", encoding="utf-8") as fh:
        fh.write("\n# Fereld PITR recovery target\n" + cfg)
    return {"data_dir": str(pgdata), "signal_file": str(signal_file), "auto_conf": str(auto_conf)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Prepare PostgreSQL PITR recovery target")
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--wal-archive-dir", required=True)
    parser.add_argument("--target-time", required=True, help="ISO-8601 timestamp")
    parser.add_argument("--target-action", default="promote", choices=["promote", "pause", "shutdown"])
    args = parser.parse_args()
    res = prepare_pitr_data_dir(
        args.data_dir,
        wal_archive_dir=args.wal_archive_dir,
        target_time_iso=args.target_time,
        target_action=args.target_action,
    )
    print(res)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
