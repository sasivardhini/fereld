"""Compute usage, wallets, budgets and payments."""

from __future__ import annotations

import logging
import time
from typing import List, Optional

from .db_backend import db_transaction, get_db, is_postgres

log = logging.getLogger("fereld.database")


class BillingStore:
    # Compute Telemetry & Cost Metering
    @staticmethod
    def record_compute_telemetry(task: dict):
        conn = get_db()
        cursor = conn.cursor()
        created_at = task.get("created_at") or time.time()
        completed_at = task.get("completed_at") or time.time()
        started_at = task.get("started_at") or created_at
        duration = max(0.01, round(completed_at - started_at, 3))

        cpu = float(task.get("cpu") or 1.0)
        gpu = task.get("gpu")
        gpu_str = str(gpu) if gpu and gpu != "0" and gpu != "false" else ""

        # Rates: CPU $0.00004/core-sec, GPU $0.0008/gpu-sec
        cpu_cost = duration * cpu * 0.00004
        gpu_cost = duration * (0.0008 if gpu_str else 0.0)
        total_cost = round(cpu_cost + gpu_cost, 6)

        try:
            cursor.execute("""
            INSERT INTO compute_telemetry (
                task_id, org_id, app_name, function_name, worker_id,
                duration_seconds, cpu_cores, gpu_device, estimated_cost_usd, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (task_id) DO UPDATE SET
                org_id = EXCLUDED.org_id,
                app_name = EXCLUDED.app_name,
                function_name = EXCLUDED.function_name,
                worker_id = EXCLUDED.worker_id,
                duration_seconds = EXCLUDED.duration_seconds,
                cpu_cores = EXCLUDED.cpu_cores,
                gpu_device = EXCLUDED.gpu_device,
                estimated_cost_usd = EXCLUDED.estimated_cost_usd,
                created_at = EXCLUDED.created_at
            """, (
                task["task_id"], task.get("org_id") or "default-org",
                task.get("app_name", "default"), task.get("function_name", "fn"),
                task.get("worker_id", "local"), duration, cpu, gpu_str, total_cost, completed_at
            ))
            conn.commit()
        except Exception:
            log.warning("Could not record compute telemetry for task %s", str(task.get("task_id"))[:8], exc_info=True)
        finally:
            conn.close()

    @staticmethod
    def get_compute_summary(org_id: Optional[str] = None) -> dict:
        conn = get_db()
        cursor = conn.cursor()
        where_clause = " WHERE org_id = ?" if org_id else ""
        params = (org_id,) if org_id else ()
        cursor.execute(f"""
        SELECT
            COUNT(*) as total_tasks,
            SUM(duration_seconds) as total_duration,
            SUM(duration_seconds * cpu_cores) as total_cpu_seconds,
            SUM(CASE WHEN gpu_device != '' THEN duration_seconds ELSE 0 END) as total_gpu_seconds,
            SUM(estimated_cost_usd) as total_estimated_cost
        FROM compute_telemetry{where_clause}
        """, params)
        row = cursor.fetchone()
        tot_tasks = row["total_tasks"] or 0
        tot_duration = round(row["total_duration"] or 0, 2)
        tot_cpu_sec = round(row["total_cpu_seconds"] or 0, 2)
        tot_gpu_sec = round(row["total_gpu_seconds"] or 0, 2)
        tot_cost = round(row["total_estimated_cost"] or 0, 4)

        cursor.execute(f"""
        SELECT
            app_name,
            COUNT(*) as task_count,
            SUM(duration_seconds) as duration,
            SUM(estimated_cost_usd) as cost
        FROM compute_telemetry{where_clause}
        GROUP BY app_name
        ORDER BY cost DESC
        LIMIT 10
        """, params)
        apps_breakdown = [
            {
                "app_name": r["app_name"],
                "task_count": r["task_count"],
                "duration": round(r["duration"] or 0, 2),
                "cost": round(r["cost"] or 0, 4)
            }
            for r in cursor.fetchall()
        ]

        conn.close()
        return {
            "total_tasks": tot_tasks,
            "total_duration_seconds": tot_duration,
            "total_cpu_seconds": tot_cpu_sec,
            "total_gpu_seconds": tot_gpu_sec,
            "total_estimated_cost_usd": tot_cost,
            "apps": apps_breakdown
        }

    @staticmethod
    def _usd_to_cents(amount_usd: float) -> int:
        from decimal import ROUND_HALF_UP, Decimal
        return int((Decimal(str(amount_usd)) * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    @staticmethod
    def _ensure_org_and_wallet(cursor, org_id: str, initial_cents: int = 0) -> None:
        now = time.time()
        cursor.execute(
            "INSERT INTO organizations (org_id, name, created_at) VALUES (?, ?, ?) ON CONFLICT (org_id) DO NOTHING",
            (org_id, org_id, now),
        )
        cursor.execute(
            """
            INSERT INTO billing_wallets (
                org_id, balance_usd, total_spent_usd, auto_recharge,
                created_at, updated_at, balance_cents, total_spent_cents
            )
            VALUES (?, ?, ?, 0, ?, ?, ?, 0)
            ON CONFLICT (org_id) DO NOTHING
            """,
            (org_id, initial_cents / 100.0, 0.0, now, now, initial_cents),
        )

    @classmethod
    def get_wallet(cls, org_id: str = "default-org") -> dict:
        with db_transaction(immediate=True) as (conn, cursor):
            init_cents = 5000 if org_id == "default-org" else 0
            cls._ensure_org_and_wallet(cursor, org_id, initial_cents=init_cents)
            cursor.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
            row = cursor.fetchone()
            return dict(row) if row else {"org_id": org_id, "balance_usd": 0.0, "balance_cents": 0, "total_spent_usd": 0.0, "total_spent_cents": 0}

    @classmethod
    def topup_wallet(cls, org_id: str, amount_usd: float, description: str = "Wallet Top-Up", idempotency_key: Optional[str] = None) -> dict:
        import math
        import uuid
        if not math.isfinite(amount_usd) or amount_usd <= 0:
            raise ValueError("Credit amount must be finite and positive")
        cents = cls._usd_to_cents(amount_usd)
        if cents <= 0:
            raise ValueError("Top-up amount must be positive")
        now = time.time()
        with db_transaction(immediate=True) as (conn, cursor):
            cls._ensure_org_and_wallet(cursor, org_id, initial_cents=0)
            if idempotency_key:
                cursor.execute(
                    "SELECT transaction_id FROM billing_transactions WHERE org_id = ? AND idempotency_key = ?",
                    (org_id, idempotency_key),
                )
                if cursor.fetchone():
                    cursor.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
                    return dict(cursor.fetchone())

            cursor.execute(
                """
                UPDATE billing_wallets
                SET balance_cents = balance_cents + ?,
                    balance_usd = (balance_cents + ?) / 100.0,
                    updated_at = ?
                WHERE org_id = ?
                """,
                (cents, cents, now, org_id),
            )
            tx_id = f"tx_{uuid.uuid4().hex[:12]}"
            cursor.execute(
                """
                INSERT INTO billing_transactions (
                    transaction_id, org_id, amount_usd, amount_cents, type, description, task_id, idempotency_key, created_at
                )
                VALUES (?, ?, ?, ?, 'TOPUP', ?, NULL, ?, ?)
                """,
                (tx_id, org_id, cents / 100.0, cents, description, idempotency_key, now),
            )
            cursor.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
            return dict(cursor.fetchone())

    @classmethod
    def deduct_wallet(cls, org_id: str, amount_usd: float, task_id: Optional[str] = None, description: str = "Compute Usage") -> bool:
        import math
        import uuid
        if not math.isfinite(amount_usd) or amount_usd <= 0:
            raise ValueError("Debit amount must be finite and positive")
        cents = cls._usd_to_cents(amount_usd)
        if cents == 0:
            return True
        now = time.time()
        with db_transaction(immediate=True) as (conn, cursor):
            init_cents = 5000 if org_id == "default-org" else 0
            cls._ensure_org_and_wallet(cursor, org_id, initial_cents=init_cents)
            if is_postgres():
                cursor.execute("SELECT balance_cents FROM billing_wallets WHERE org_id = ? FOR UPDATE", (org_id,))
            if task_id is not None:
                cursor.execute(
                    "SELECT amount_cents, amount_usd FROM billing_transactions WHERE org_id = ? AND task_id = ? AND type = 'TASK_DEDUCTION'",
                    (org_id, task_id),
                )
                prior = cursor.fetchone()
                if prior is not None:
                    prior_cents = int(prior["amount_cents"]) if prior["amount_cents"] else cls._usd_to_cents(prior["amount_usd"])
                    if prior_cents != cents:
                        raise ValueError("Conflicting amount for previously charged task")
                    return True
            cursor.execute(
                """
                UPDATE billing_wallets
                SET balance_cents = balance_cents - ?,
                    total_spent_cents = total_spent_cents + ?,
                    balance_usd = (balance_cents - ?) / 100.0,
                    total_spent_usd = (total_spent_cents + ?) / 100.0,
                    updated_at = ?
                WHERE org_id = ? AND balance_cents >= ?
                """,
                (cents, cents, cents, cents, now, org_id, cents),
            )
            if cursor.rowcount == 0:
                return False
            tx_id = f"tx_{uuid.uuid4().hex[:12]}"
            cursor.execute(
                """
                INSERT INTO billing_transactions (
                    transaction_id, org_id, amount_usd, amount_cents, type, description, task_id, created_at
                )
                VALUES (?, ?, ?, ?, 'TASK_DEDUCTION', ?, ?, ?)
                """,
                (tx_id, org_id, cents / 100.0, cents, description, task_id, now),
            )
            return True

    @classmethod
    def reconcile_refund_or_chargeback(
        cls,
        org_id: str,
        amount_usd: float,
        *,
        kind: str = "REFUND",
        idempotency_key: str,
        description: str = "Billing reconciliation",
    ) -> dict:
        import uuid
        cents = cls._usd_to_cents(amount_usd)
        if cents <= 0:
            raise ValueError("Amount must be positive")
        tx_type = kind.upper().strip()
        if tx_type not in ("REFUND", "CHARGEBACK"):
            raise ValueError("kind must be REFUND or CHARGEBACK")
        if not idempotency_key or not idempotency_key.strip():
            raise ValueError("A reconciliation idempotency key is required")
        now = time.time()
        with db_transaction(immediate=True) as (conn, cursor):
            # Serialize a wallet's ledger changes before looking up the request.
            query = "SELECT * FROM billing_wallets WHERE org_id = ?"
            if conn.is_postgres:
                query += " FOR UPDATE"
            cursor.execute(query, (org_id,))
            wallet = cursor.fetchone()
            if not wallet:
                raise ValueError("Unknown billing wallet")
            cursor.execute(
                "SELECT type, amount_cents FROM billing_transactions WHERE org_id = ? AND idempotency_key = ?",
                (org_id, idempotency_key),
            )
            previous = cursor.fetchone()
            if previous:
                if previous["type"] != tx_type or previous["amount_cents"] != cents:
                    raise ValueError("Reconciliation key already used for a different operation")
                return dict(wallet)
            if tx_type == "CHARGEBACK" and wallet["balance_cents"] < cents:
                raise ValueError("Chargeback exceeds the available wallet balance")

            delta = cents if tx_type == "REFUND" else -cents
            cursor.execute(
                """
                UPDATE billing_wallets
                SET balance_cents = balance_cents + ?,
                    balance_usd = (balance_cents + ?) / 100.0,
                    updated_at = ?
                WHERE org_id = ?
                """,
                (delta, delta, now, org_id),
            )

            tx_id = f"tx_{uuid.uuid4().hex[:12]}"
            cursor.execute(
                """
                INSERT INTO billing_transactions (
                    transaction_id, org_id, amount_usd, amount_cents, type, description, task_id, idempotency_key, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (tx_id, org_id, cents / 100.0, cents, tx_type, description, idempotency_key, now),
            )
            cursor.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
            return dict(cursor.fetchone())

    @classmethod
    def set_org_budget(cls, org_id: str, monthly_limit_usd: float, alert_threshold_pct: int = 80) -> dict:
        cents = cls._usd_to_cents(monthly_limit_usd)
        if cents <= 0:
            raise ValueError("Budget limit must be positive")
        now = time.time()
        with db_transaction(immediate=True) as (conn, cursor):
            cls._ensure_org_and_wallet(cursor, org_id, initial_cents=0)
            cursor.execute(
                """
                INSERT INTO org_budgets (org_id, monthly_limit_cents, alert_threshold_pct, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (org_id) DO UPDATE SET
                    monthly_limit_cents = EXCLUDED.monthly_limit_cents,
                    alert_threshold_pct = EXCLUDED.alert_threshold_pct,
                    updated_at = EXCLUDED.updated_at
                """,
                (org_id, cents, int(alert_threshold_pct), now),
            )
            cursor.execute("SELECT * FROM org_budgets WHERE org_id = ?", (org_id,))
            return dict(cursor.fetchone())

    @staticmethod
    def check_budget_allowed(org_id: str) -> dict:
        conn = get_db()
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT monthly_limit_cents, alert_threshold_pct FROM org_budgets WHERE org_id = ?", (org_id,))
            b = cursor.fetchone()
            if not b:
                return {"allowed": True, "has_budget": False}
            cursor.execute("SELECT total_spent_cents FROM billing_wallets WHERE org_id = ?", (org_id,))
            w = cursor.fetchone()
            spent = int(w["total_spent_cents"]) if w and w["total_spent_cents"] is not None else 0
            limit_c = int(b["monthly_limit_cents"])
            pct = (spent / limit_c * 100.0) if limit_c > 0 else 0.0
            return {
                "allowed": spent < limit_c,
                "has_budget": True,
                "spent_cents": spent,
                "monthly_limit_cents": limit_c,
                "alert_triggered": pct >= int(b["alert_threshold_pct"]),
            }
        finally:
            cursor.close()
            conn.close()

    @classmethod
    def record_project_cost(cls, org_id: str, project_id: str, app_name: str, amount_usd: float) -> None:
        cents = cls._usd_to_cents(amount_usd)
        with db_transaction(immediate=True) as (conn, cursor):
            cursor.execute(
                """
                INSERT INTO project_cost_allocation (org_id, project_id, app_name, cost_cents, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (org_id, project_id, app_name, cents, time.time()),
            )

    @staticmethod
    def get_project_cost_allocation(org_id: str) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT project_id, app_name, COALESCE(SUM(cost_cents), 0) AS total_cost_cents
                FROM project_cost_allocation
                WHERE org_id = ?
                GROUP BY project_id, app_name
                ORDER BY total_cost_cents DESC
                """,
                (org_id,),
            )
            return [dict(r) for r in cursor.fetchall()]
        finally:
            cursor.close()
            conn.close()

    @staticmethod
    def list_transactions(org_id: str = "default-org", limit: int = 50) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM billing_transactions WHERE org_id = ? ORDER BY created_at DESC LIMIT ?", (org_id, limit))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows

    @classmethod
    def create_payment_binding(cls, org_id: str, amount_usd: float, currency: str = "usd", binding_id: Optional[str] = None) -> dict:
        import uuid
        cents = cls._usd_to_cents(amount_usd)
        if cents <= 0:
            raise ValueError("Payment binding amount must be positive")
        bid = binding_id or f"cs_srv_{uuid.uuid4().hex[:16]}"
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cls._ensure_org_and_wallet(cur, org_id, initial_cents=0)
            cur.execute(
                """
                INSERT INTO payment_bindings (binding_id, org_id, amount_cents, currency, status, refunded_cents, created_at)
                VALUES (?, ?, ?, ?, 'PENDING', 0, ?)
                """,
                (bid, org_id, cents, currency.lower().strip(), now),
            )
            cur.execute("SELECT * FROM payment_bindings WHERE binding_id = ?", (bid,))
            return dict(cur.fetchone())

    @classmethod
    def reconcile_stripe_payment(
        cls,
        event_id: str,
        event_type: str,
        binding_id: str,
        amount_cents: int,
        currency: str,
        refunded_total_cents: int = 0,
        payment_intent_id: Optional[str] = None,
        charge_id: Optional[str] = None,
    ) -> dict:
        import uuid
        now = time.time()
        idem_key = f"stripe:{event_id}"
        with db_transaction(immediate=True) as (conn, cur):
            lock_suffix = " FOR UPDATE" if conn.is_postgres else ""
            binding = None
            if binding_id:
                cur.execute(f"SELECT * FROM payment_bindings WHERE binding_id = ?{lock_suffix}", (binding_id,))
                binding = cur.fetchone()
            if not binding and payment_intent_id:
                cur.execute(f"SELECT * FROM payment_bindings WHERE payment_intent_id = ?{lock_suffix}", (payment_intent_id,))
                binding = cur.fetchone()
            if not binding and charge_id:
                cur.execute(f"SELECT * FROM payment_bindings WHERE charge_id = ?{lock_suffix}", (charge_id,))
                binding = cur.fetchone()
            if not binding:
                raise KeyError(f"Server-created payment binding not found (binding={binding_id}, pi={payment_intent_id}, ch={charge_id})")
            resolved_binding_id = binding["binding_id"]
            org_id = binding["org_id"]
            if str(binding["currency"]).lower() != currency.lower():
                raise ValueError("Currency mismatch against server-created payment binding")

            if event_type == "checkout.session.completed":
                if int(binding["amount_cents"]) != int(amount_cents):
                    raise ValueError("Amount mismatch against server-created payment binding")
                cur.execute(
                    "SELECT transaction_id FROM billing_transactions WHERE org_id = ? AND idempotency_key = ?",
                    (org_id, idem_key),
                )
                if cur.fetchone():
                    cur.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
                    return {"status": "ALREADY_SETTLED", "org_id": org_id, "wallet": dict(cur.fetchone())}

                # Payment-level atomic deduplication: only PENDING -> SETTLED transitions may credit!
                cur.execute(
                    """
                    UPDATE payment_bindings
                    SET status = 'SETTLED',
                        settled_at = ?,
                        payment_intent_id = COALESCE(?, payment_intent_id),
                        charge_id = COALESCE(?, charge_id)
                    WHERE binding_id = ? AND status = 'PENDING'
                    """,
                    (now, payment_intent_id, charge_id, resolved_binding_id),
                )
                if cur.rowcount == 1:
                    cls._ensure_org_and_wallet(cur, org_id, initial_cents=0)
                    cur.execute(
                        """
                        UPDATE billing_wallets
                        SET balance_cents = balance_cents + ?,
                            balance_usd = (balance_cents + ?) / 100.0,
                            updated_at = ?
                        WHERE org_id = ?
                        """,
                        (amount_cents, amount_cents, now, org_id),
                    )
                    cur.execute(
                        """
                        INSERT INTO billing_transactions
                            (transaction_id, org_id, amount_usd, amount_cents, type, description, idempotency_key, created_at)
                        VALUES (?, ?, ?, ?, 'CREDIT', ?, ?, ?)
                        """,
                        (f"tx_{uuid.uuid4().hex[:12]}", org_id, amount_cents / 100.0, amount_cents, f"Stripe {event_id}", idem_key, now),
                    )
                    status_label = "RECONCILED_CREDIT"
                else:
                    status_label = "ALREADY_SETTLED"
                cur.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
                return {"status": status_label, "org_id": org_id, "wallet": dict(cur.fetchone())}

            if event_type in ("charge.refunded", "charge.dispute.created"):
                already_refunded = int(binding["refunded_cents"] or 0)
                capped_total = min(int(refunded_total_cents), int(binding["amount_cents"]))
                delta_cents = max(0, capped_total - already_refunded)
                cur.execute(
                    "SELECT transaction_id FROM billing_transactions WHERE org_id = ? AND idempotency_key = ?",
                    (org_id, idem_key),
                )
                if delta_cents > 0 and not cur.fetchone():
                    cur.execute(
                        "UPDATE payment_bindings SET refunded_cents = ?, status = 'REFUNDED' WHERE binding_id = ? AND refunded_cents = ?",
                        (already_refunded + delta_cents, resolved_binding_id, already_refunded),
                    )
                    if cur.rowcount == 1:
                        cur.execute(
                            """
                            UPDATE billing_wallets
                            SET balance_cents = CASE WHEN balance_cents >= ? THEN balance_cents - ? ELSE 0 END,
                                balance_usd = (CASE WHEN balance_cents >= ? THEN balance_cents - ? ELSE 0 END) / 100.0,
                                updated_at = ?
                            WHERE org_id = ?
                            """,
                            (delta_cents, delta_cents, delta_cents, delta_cents, now, org_id),
                        )
                        kind = "REFUND" if event_type == "charge.refunded" else "CHARGEBACK"
                        cur.execute(
                            """
                            INSERT INTO billing_transactions
                                (transaction_id, org_id, amount_usd, amount_cents, type, description, idempotency_key, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (f"tx_{uuid.uuid4().hex[:12]}", org_id, -(delta_cents / 100.0), -delta_cents, kind, f"Stripe {event_type} {event_id}", idem_key, now),
                        )
                cur.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
                return {"status": "RECONCILED_REFUND", "delta_cents": delta_cents, "org_id": org_id, "wallet": dict(cur.fetchone())}

            return {"status": "IGNORED_EVENT", "org_id": org_id}
