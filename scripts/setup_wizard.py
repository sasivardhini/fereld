"""Interactive / non-interactive secure credential setup wizard for OpenModal."""
from __future__ import annotations

import argparse
import base64
import os
from pathlib import Path
import secrets


def generate_env_file(output_path: Path, *, host: str = "127.0.0.1", database_url: str = "", force: bool = False) -> Path:
    output_path = output_path.expanduser().resolve()
    if output_path.exists() and not force:
        raise FileExistsError(f"Refusing to overwrite existing {output_path}; pass --force to replace")

    api_key = f"om_live_{secrets.token_urlsafe(32)}"
    cluster_token = f"om_cluster_{secrets.token_urlsafe(32)}"
    secret_key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")

    lines = [
        f"OPENMODAL_HOST={host}",
        f"OPENMODAL_API_KEY={api_key}",
        f"OPENMODAL_CLUSTER_TOKEN={cluster_token}",
        f"OPENMODAL_SECRET_KEY={secret_key}",
    ]
    if database_url.strip():
        lines.append(f"OPENMODAL_DATABASE_URL={database_url.strip()}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(output_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, ("\n".join(lines) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return output_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate secure OpenModal environment credentials")
    parser.add_argument("--output", default=".env.openmodal", help="Output env file path")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (127.0.0.1 or 0.0.0.0)")
    parser.add_argument("--database-url", default="", help="Optional PostgreSQL DSN")
    parser.add_argument("--force", action="store_true", help="Overwrite existing file")
    parser.add_argument("--non-interactive", action="store_true", help="Skip prompts and use flags")
    args = parser.parse_args()

    host = args.host
    db_url = args.database_url
    if not args.non_interactive:
        entered_host = input(f"Bind host [{host}]: ").strip()
        if entered_host:
            host = entered_host
        entered_db = input("PostgreSQL URL (leave blank for SQLite): ").strip()
        if entered_db:
            db_url = entered_db

    path = generate_env_file(Path(args.output), host=host, database_url=db_url, force=args.force)
    print(f"Generated secure 0600 credentials at {path}")


if __name__ == "__main__":
    main()
