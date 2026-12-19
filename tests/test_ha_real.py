"""Leadership tests for the control-plane HA layer against the real database layer.

Two (or three) simulated control-plane nodes compete for the `scheduler_leader` lease exactly the way
`CronScheduler._loop` does: each calls `HACoordinator.try_acquire_or_renew_lease` with its own node id.

Run from repository root: python -m unittest discover -s tests -p test_ha_real.py
"""
import asyncio
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from control_plane import config
from control_plane.database import Database, init_db
from control_plane.db_backend import close_all_pools, get_db
from control_plane.ha_coordinator import HACoordinator
from control_plane.routes import cluster_ha

LEASE = "scheduler_leader"
ROOT = {"role": "admin", "is_root_admin": True}
REPO_ROOT = Path(__file__).resolve().parents[1]


def _pg_dsn_available() -> str:
    dsn = os.getenv("FERELD_TEST_POSTGRES_URL", "postgresql://sasivardhini@localhost:5432/fereld_test")
    try:
        import psycopg
        with psycopg.connect(dsn, connect_timeout=2) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        return dsn
    except Exception:
        return ""


class _SimulatedNode:
    """Background loop that renews the scheduler lease for one node id, like the scheduler does."""

    def __init__(self, node_id: str, interval: float = 0.05, ttl: float = 15.0):
        self.node_id = node_id
        self.interval = interval
        self.ttl = ttl
        self.results = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self._stop.is_set():
            try:
                self.results.append(HACoordinator.try_acquire_or_renew_lease(LEASE, holder_id=self.node_id, ttl_seconds=self.ttl))
            except Exception as exc:  # pragma: no cover - surfaced through assertions
                self.results.append({"error": repr(exc)})
            self._stop.wait(self.interval)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=5)


class _LeadershipMixin:
    def _acquire(self, node, now, ttl=15.0):
        return HACoordinator.try_acquire_or_renew_lease(LEASE, holder_id=node, ttl_seconds=ttl, now=now)

    def test_two_nodes_acquire_lapse_takeover_and_fencing(self):
        a = self._acquire("node-a", now=1000.0)
        self.assertTrue(a["is_leader"])
        token_a = a["fencing_token"]

        b = self._acquire("node-b", now=1001.0)
        self.assertFalse(b["is_leader"])
        self.assertEqual(b["holder_id"], "node-a")

        renew = self._acquire("node-a", now=1005.0)
        self.assertTrue(renew["is_leader"])
        self.assertEqual(renew["fencing_token"], token_a)

        # node-a stops renewing (crash/pause); once its lease lapses node-b takes over with a higher token
        self.assertFalse(self._acquire("node-b", now=1019.0)["is_leader"])
        b2 = self._acquire("node-b", now=1021.0)
        self.assertTrue(b2["is_leader"])
        self.assertGreater(b2["fencing_token"], token_a)

        # the stale leader resumes and is fenced out
        stale = self._acquire("node-a", now=1022.0)
        self.assertFalse(stale["is_leader"])
        self.assertEqual(stale["holder_id"], "node-b")

        # a voluntary release hands over immediately, still with a higher token
        self.assertTrue(HACoordinator.release_lease(LEASE, holder_id="node-b"))
        a3 = self._acquire("node-a", now=1023.0)
        self.assertTrue(a3["is_leader"])
        self.assertGreater(a3["fencing_token"], b2["fencing_token"])

    def test_replacement_process_with_same_node_id_fences_out_paused_original(self):
        # Process 1 of node-x leads; it is paused (SIGSTOP / frozen VM) past its lease.
        p1 = self._acquire("node-x", now=2000.0)
        self.assertTrue(p1["is_leader"])
        p1_tokens = dict(HACoordinator._held_tokens)

        # A replacement process starts with the same FERELD_NODE_ID (no tokens of its own).
        HACoordinator._held_tokens.clear()
        self.assertFalse(self._acquire("node-x", now=2005.0)["is_leader"], "a new process must not adopt a live lease")
        p2 = self._acquire("node-x", now=2016.0)
        self.assertTrue(p2["is_leader"])
        self.assertGreater(p2["fencing_token"], p1["fencing_token"])
        p2_tokens = dict(HACoordinator._held_tokens)

        # Process 1 resumes: it can neither renew nor pass the fencing check.
        HACoordinator._held_tokens.clear()
        HACoordinator._held_tokens.update(p1_tokens)
        stale = self._acquire("node-x", now=2017.0)
        self.assertFalse(stale["is_leader"])
        self.assertFalse(HACoordinator.still_leader(p1["fencing_token"], LEASE, holder_id="node-x", now=2017.0))

        # Process 2 keeps renewing under its own token.
        HACoordinator._held_tokens.clear()
        HACoordinator._held_tokens.update(p2_tokens)
        renew = self._acquire("node-x", now=2018.0)
        self.assertTrue(renew["is_leader"])
        self.assertEqual(renew["fencing_token"], p2["fencing_token"])

    def test_transfer_steps_down_leader_and_only_target_acquires(self):
        a = self._acquire("node-a", now=2000.0)
        self.assertTrue(a["is_leader"])
        req = HACoordinator.request_lease_transfer("node-b", LEASE, timeout_seconds=30.0, now=2001.0)
        self.assertTrue(req["requested"])

        # target cannot jump the queue while the holder's lease is still live
        self.assertFalse(self._acquire("node-b", now=2001.5)["is_leader"])

        # the holder's next renewal steps it down instead of renewing
        step = self._acquire("node-a", now=2002.0)
        self.assertFalse(step["is_leader"])
        self.assertTrue(step["stepped_down"])
        self.assertEqual(step["transfer_pending_to"], "node-b")

        # a third node cannot grab the released lease while the transfer is pending
        self.assertFalse(self._acquire("node-c", now=2002.5)["is_leader"])
        # nor can the old leader re-take it
        self.assertFalse(self._acquire("node-a", now=2002.6)["is_leader"])

        b = self._acquire("node-b", now=2003.0)
        self.assertTrue(b["is_leader"])
        self.assertEqual(b["fencing_token"], a["fencing_token"] + 1)
        self.assertIsNone(HACoordinator.get_pending_transfer(LEASE, now=2003.0))

        # transfer fulfilled: the old leader is fenced out, normal lease rules apply again
        old = self._acquire("node-a", now=2004.0)
        self.assertFalse(old["is_leader"])
        self.assertNotIn("transfer_pending_to", old)
        self.assertTrue(self._acquire("node-b", now=2005.0)["is_leader"])

    def test_transfer_expires_when_target_never_acquires(self):
        a = self._acquire("node-a", now=3000.0)
        HACoordinator.request_lease_transfer("node-ghost", LEASE, timeout_seconds=5.0, now=3001.0)
        self.assertTrue(self._acquire("node-a", now=3002.0)["stepped_down"])
        self.assertFalse(self._acquire("node-b", now=3003.0)["is_leader"])
        # deadline passed: ordinary election resumes, token still increases
        b = self._acquire("node-b", now=3007.0)
        self.assertTrue(b["is_leader"])
        self.assertGreater(b["fencing_token"], a["fencing_token"])

    def test_transfer_to_current_holder_is_a_no_op(self):
        a = self._acquire("node-a", now=4000.0)
        req = HACoordinator.request_lease_transfer("node-a", LEASE, timeout_seconds=30.0, now=4001.0)
        self.assertTrue(req["already_leader"])
        renew = self._acquire("node-a", now=4002.0)
        self.assertTrue(renew["is_leader"])
        self.assertEqual(renew["fencing_token"], a["fencing_token"])

    def test_elect_endpoint_hands_over_real_lease(self):
        Database.register_ha_node("node-a", "10.0.0.1", 8080)
        Database.register_ha_node("node-b", "10.0.0.2", 8080)
        with _SimulatedNode("node-a"):
            deadline = time.time() + 5
            while time.time() < deadline and not (HACoordinator.get_lease_status(LEASE) or {}).get("holder_id") == "node-a":
                time.sleep(0.02)
            before = HACoordinator.get_lease_status(LEASE)
            self.assertEqual(before["holder_id"], "node-a")
            with _SimulatedNode("node-b"):
                res = asyncio.run(cluster_ha.elect_leader(cluster_ha.ElectLeaderRequest(node_id="node-b", wait_seconds=5), ROOT))
                self.assertEqual(res["status"], "TRANSFERRED")
                self.assertEqual(res["lease"]["holder_id"], "node-b")
                self.assertGreater(res["lease"]["fencing_token"], before["fencing_token"])
                time.sleep(0.2)  # both loops keep running: node-a must stay fenced out
                after = HACoordinator.get_lease_status(LEASE)
                self.assertEqual(after["holder_id"], "node-b")
                self.assertEqual(after["fencing_token"], res["lease"]["fencing_token"])

                again = asyncio.run(cluster_ha.elect_leader(cluster_ha.ElectLeaderRequest(node_id="node-b", wait_seconds=1), ROOT))
                self.assertEqual(again["status"], "ALREADY_LEADER")

                with patch.object(cluster_ha.HACoordinator, "get_node_id", return_value="node-b"):
                    status = asyncio.run(cluster_ha.get_ha_status({}))
                self.assertTrue(status["is_leader"])
                self.assertEqual(status["leader"]["node_id"], "node-b")
                roles = {n["node_id"]: n["role"] for n in status["nodes"]}
                self.assertEqual(roles, {"node-a": "FOLLOWER", "node-b": "LEADER"})

    def test_elect_endpoint_times_out_and_withdraws(self):
        Database.register_ha_node("node-a", "10.0.0.1", 8080)
        Database.register_ha_node("node-silent", "10.0.0.3", 8080)  # registered but never runs a scheduler
        with _SimulatedNode("node-a"):
            deadline = time.time() + 5
            while time.time() < deadline and not (HACoordinator.get_lease_status(LEASE) or {}).get("holder_id") == "node-a":
                time.sleep(0.02)
            token = HACoordinator.get_lease_status(LEASE)["fencing_token"]
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(cluster_ha.elect_leader(cluster_ha.ElectLeaderRequest(node_id="node-silent", wait_seconds=0.5), ROOT))
            self.assertEqual(ctx.exception.status_code, 504)
            self.assertEqual(ctx.exception.detail["status"], "TIMED_OUT")
            self.assertIsNone(HACoordinator.get_pending_transfer(LEASE))
            # the transfer was withdrawn, so the ordinary loop re-takes the lease (with a new token)
            deadline = time.time() + 5
            while time.time() < deadline and not (HACoordinator.get_lease_status(LEASE) or {}).get("is_active"):
                time.sleep(0.02)
            lease = HACoordinator.get_lease_status(LEASE)
            self.assertEqual(lease["holder_id"], "node-a")
            self.assertGreater(int(lease["fencing_token"]), int(token))

    def test_elect_endpoint_rejects_unknown_stale_and_non_root(self):
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(cluster_ha.elect_leader(cluster_ha.ElectLeaderRequest(node_id="nope"), ROOT))
        self.assertEqual(ctx.exception.status_code, 404)

        Database.register_ha_node("node-stale", "10.0.0.4", 8080)
        conn = get_db()
        conn.execute("UPDATE ha_cluster_nodes SET last_heartbeat = ? WHERE node_id = ?", (time.time() - 120, "node-stale"))
        conn.commit()
        conn.close()
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(cluster_ha.elect_leader(cluster_ha.ElectLeaderRequest(node_id="node-stale"), ROOT))
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIsNone(HACoordinator.get_pending_transfer(LEASE))

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(cluster_ha.elect_leader(cluster_ha.ElectLeaderRequest(node_id="node-stale"), {"role": "admin"}))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_registry_labels_never_promote_a_leader(self):
        Database.register_ha_node("node-x", "10.0.0.5", 8080, role="LEADER")
        Database.register_ha_node("node-y", "10.0.0.6", 8080, role="FOLLOWER")
        nodes = {n["node_id"]: n for n in Database.list_ha_nodes()}
        self.assertEqual(nodes["node-x"]["role"], "FOLLOWER")  # no lease held -> not a leader
        self.assertTrue(HACoordinator.try_acquire_or_renew_lease(LEASE, holder_id="node-y", ttl_seconds=15.0)["is_leader"])
        nodes = {n["node_id"]: n for n in Database.list_ha_nodes()}
        self.assertEqual(nodes["node-y"]["role"], "LEADER")
        self.assertEqual(nodes["node-x"]["role"], "FOLLOWER")

    def test_membership_registers_advertised_address_and_deactivates(self):
        async def _run():
            with patch.dict(os.environ, {"FERELD_ADVERTISE_URL": "https://cp-1.internal.example:9443"}), \
                 patch.object(cluster_ha.HACoordinator, "get_node_id", return_value="cp-membership"):
                info = cluster_ha.start_membership(interval=0.05)
                await asyncio.sleep(0.15)
                node = Database.get_ha_node("cp-membership")
                await cluster_ha.stop_membership()
                return info, node, Database.get_ha_node("cp-membership")

        info, node, after = asyncio.run(_run())
        self.assertEqual(info, {"node_id": "cp-membership", "host": "cp-1.internal.example", "port": 9443})
        self.assertEqual((node["host"], node["port"], node["is_active"]), ("cp-1.internal.example", 9443, 1))
        self.assertEqual(after["is_active"], 0)


class TestSQLiteHAReal(_LeadershipMixin, unittest.TestCase):
    def setUp(self):
        HACoordinator._held_tokens.clear()
        self._orig_db_url = config.DATABASE_URL
        self._orig_db_path = config.DB_PATH
        self._tmp = tempfile.TemporaryDirectory()
        config.DATABASE_URL = ""
        config.DB_PATH = Path(self._tmp.name) / "test_ha_real.db"
        init_db()

    def tearDown(self):
        config.DATABASE_URL = self._orig_db_url
        config.DB_PATH = self._orig_db_path
        self._tmp.cleanup()


class TestPostgresHAReal(_LeadershipMixin, unittest.TestCase):
    _pg_dsn = _pg_dsn_available()

    @classmethod
    def setUpClass(cls):
        if not cls._pg_dsn:
            raise unittest.SkipTest("PostgreSQL test instance not available")

    def setUp(self):
        HACoordinator._held_tokens.clear()
        self._orig_db_url = config.DATABASE_URL
        config.DATABASE_URL = self._pg_dsn
        import psycopg
        with psycopg.connect(self._pg_dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
            conn.commit()
        init_db()

    def tearDown(self):
        close_all_pools()
        config.DATABASE_URL = self._orig_db_url


class TestNoImportTimeRegistration(unittest.TestCase):
    def test_importing_routes_registers_no_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "import.db"
            code = (
                "from control_plane.database import init_db; init_db()\n"
                "import control_plane.routes.cluster_ha\n"
                "import control_plane.main\n"
                "from control_plane.db_backend import get_db\n"
                "c = get_db(); print(c.execute('SELECT COUNT(*) AS n FROM ha_cluster_nodes').fetchone()['n'])\n"
            )
            env = {**os.environ, "FERELD_DB_PATH": str(db_path), "FERELD_DATABASE_URL": "",
                   "PYTHONPATH": f"{REPO_ROOT}{os.pathsep}{REPO_ROOT / 'sdk'}"}
            out = subprocess.run([sys.executable, "-c", code], cwd=tmp, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(out.stdout.strip().splitlines()[-1], "0")


if __name__ == "__main__":
    unittest.main()
