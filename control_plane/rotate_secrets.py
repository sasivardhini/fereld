"""Offline, all-or-nothing master key rotation. Stop all writers before use."""
import os

from .db_backend import db_transaction
from .security import decrypt_secret_payload, encrypt_secret_payload

# Only fixed schema identifiers can enter SQL.
_COLUMNS = {
    "secrets": (("org_id", "secret_name"), ("env_vars_json",)),
    "environments": (("env_id",), ("variables_enc",)),
    "managed_services": (("service_id",), ("connection_uri_enc",)),
    "tasks": (("task_id",), ("env_json", "secrets_json")),
    "web_endpoints": (("endpoint_key",), ("secrets_json",)),
}


def rotate_secrets() -> int:
    current = os.environ.get("FERELD_MASTER_KEY", "").strip()
    replacement = os.environ.get("FERELD_NEW_MASTER_KEY", "").strip()
    if not current or len(replacement) < 32 or current == replacement:
        raise ValueError("Supply the current key and a different new key of at least 32 characters")
    changed = 0
    with db_transaction(immediate=True) as (conn, cur):
        if conn.is_postgres:
            cur.execute("LOCK TABLE " + ", ".join(_COLUMNS) + " IN EXCLUSIVE MODE")
        for table, (keys, fields) in _COLUMNS.items():
            where = " AND ".join(f"{k} = ?" for k in keys)
            for field in fields:
                cur.execute(f"SELECT {', '.join(keys)}, {field} FROM {table} WHERE {field} LIKE ?", ("enc_v1:%",))
                for row in cur.fetchall():
                    value = decrypt_secret_payload(row[field])
                    sealed = encrypt_secret_payload(value, master_key=replacement)
                    cur.execute(f"UPDATE {table} SET {field} = ? WHERE {where}", (sealed, *(row[k] for k in keys)))
                    if cur.rowcount != 1:
                        raise RuntimeError("Unexpected number of rows during rotation")
                    changed += 1
    return changed


if __name__ == "__main__":
    print(f"Rotated {rotate_secrets()} encrypted fields. Update the active key before restarting.")
