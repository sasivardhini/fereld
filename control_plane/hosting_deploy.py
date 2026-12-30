"""App deployment and rollback, and the gateway switch between containers."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid
from typing import Any, Callable, Dict, Optional

from .db_backend import db_transaction
from .hosting_containers import checked_image_ref

log = logging.getLogger("fereld.hosting")


class Deployments:
    @staticmethod
    def _assert_lease_held(lock_name: str, holder: str, expected_token: int) -> None:
        from .ha_coordinator import HACoordinator

        cur_lease = HACoordinator.get_lease_status(lock_name)
        if (
            not cur_lease
            or not cur_lease.get("is_active")
            or cur_lease.get("holder_id") != holder
            or int(cur_lease.get("fencing_token", 0)) != int(expected_token)
        ):
            raise RuntimeError(f"Deployment fencing token {expected_token} lost for '{lock_name}'")

    @classmethod
    def _execute_with_lease_renewal(
        cls,
        lock_name: str,
        holder: str,
        initial_token: int,
        fn: Callable[[Callable[[], None]], Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Executes `fn(fence_check)` while renewing `lock_name` and enforcing fencing before side effects."""
        from .ha_coordinator import HACoordinator

        stop_ev = threading.Event()
        lost_flag = {"lost": False}

        def _renewer() -> None:
            while not stop_ev.wait(15.0):
                res = HACoordinator.try_acquire_or_renew_lease(lock_name, holder_id=holder, ttl_seconds=60.0)
                if not res["is_leader"] or int(res["fencing_token"]) != int(initial_token):
                    lost_flag["lost"] = True
                    return

        def _fence_check() -> None:
            if cls._shutdown_event.is_set():
                raise RuntimeError(f"Deployment aborted due to control-plane shutdown for '{lock_name}'")
            if lost_flag["lost"]:
                raise RuntimeError(f"Deployment fencing token {initial_token} lost for lock '{lock_name}'")
            cls._assert_lease_held(lock_name, holder, initial_token)

        t = threading.Thread(target=_renewer, daemon=True)
        t.start()
        try:
            out = fn(_fence_check)
        finally:
            stop_ev.set()
            t.join(timeout=1.0)
        _fence_check()
        return out

    @staticmethod
    def _atomic_write_text(path_obj: Any, content: str) -> None:
        path_obj.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path_obj.parent / f".{path_obj.name}.tmp.{uuid.uuid4().hex[:8]}"
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(str(tmp_path), str(path_obj))

    @classmethod
    def _switch_gateway_traffic(
        cls,
        app: Dict[str, Any],
        candidate_name: str,
        host_port: Optional[int],
        deployment_id: Optional[str] = None,
    ) -> None:
        """
        Atomically updates complete multi-app gateway routes under a distributed + local lock,
        reloads gateway, and rolls back config on reload failure or timeout.
        """
        if not host_port:
            return
        from pathlib import Path

        from .ha_coordinator import HACoordinator
        from .networking import generate_caddyfile, validate_route

        domain = app.get("custom_domain") or f"{app['name']}.{app['org_id']}.fereld.local"
        cfg_path_str = os.getenv("FERELD_GATEWAY_CONFIG_PATH", "").strip()
        if not cfg_path_str:
            if os.getenv("FERELD_GATEWAY_REQUIRE", "").strip() == "1":
                raise RuntimeError("FERELD_GATEWAY_CONFIG_PATH is required when FERELD_GATEWAY_REQUIRE=1")
            return

        gw_holder = f"gw:{HACoordinator.get_node_id()}:{uuid.uuid4().hex[:8]}"
        with cls._gateway_lock:
            gw_lease = HACoordinator.try_acquire_or_renew_lease("gateway_config_lock", holder_id=gw_holder, ttl_seconds=30.0)
            for _ in range(10):
                if gw_lease["is_leader"]:
                    break
                time.sleep(0.05)
                gw_lease = HACoordinator.try_acquire_or_renew_lease("gateway_config_lock", holder_id=gw_holder, ttl_seconds=30.0)
            if not gw_lease["is_leader"]:
                raise RuntimeError(f"Could not acquire distributed gateway_config_lock (held by {gw_lease.get('holder_id')})")
            try:
                cfg_path = Path(cfg_path_str)
                routes_path = Path(f"{cfg_path_str}.routes.json")
                prev_cfg = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else None
                prev_routes = routes_path.read_text(encoding="utf-8") if routes_path.exists() else None
                routes_map: Dict[str, Dict[str, Any]] = {}
                if prev_routes:
                    try:
                        routes_map = json.loads(prev_routes)
                    except Exception:
                        routes_map = {}
                for known, route in list(routes_map.items()):
                    try:
                        validate_route(route.get("domain"), route.get("health_uri", "/health"))
                    except ValueError:
                        log.warning("Dropping an invalid gateway route saved by an earlier version: %r", known)
                        del routes_map[known]
                validate_route(domain, app.get("healthcheck_path") or "/health")
                routes_map[domain] = {
                    "domain": domain,
                    "upstream": f"127.0.0.1:{host_port}",
                    "health_uri": app.get("healthcheck_path") or "/health",
                }
                caddy_cfg = generate_caddyfile(list(routes_map.values()))
                if not caddy_cfg.strip():
                    raise RuntimeError("Generated empty gateway configuration")
                cls._atomic_write_text(routes_path, json.dumps(routes_map, indent=2, sort_keys=True))
                cls._atomic_write_text(cfg_path, caddy_cfg)

                def _restore_prev_cfg() -> None:
                    if prev_cfg is not None:
                        cls._atomic_write_text(cfg_path, prev_cfg)
                    elif cfg_path.exists():
                        cfg_path.unlink(missing_ok=True)
                    if prev_routes is not None:
                        cls._atomic_write_text(routes_path, prev_routes)
                    elif routes_path.exists():
                        routes_path.unlink(missing_ok=True)

                caddy_bin = shutil.which("caddy")
                if caddy_bin:
                    val = subprocess.run(
                        [caddy_bin, "validate", "--config", str(cfg_path), "--adapter", "caddyfile"],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=15,
                    )
                    if val.returncode != 0:
                        _restore_prev_cfg()
                        raise RuntimeError(f"Caddy validation failed: {val.stderr.strip()}")

                reload_cmd = os.getenv("FERELD_GATEWAY_RELOAD_CMD", "").strip()
                if reload_cmd:
                    try:
                        proc = subprocess.run(reload_cmd.split(), capture_output=True, text=True, check=False, timeout=15)
                        rc = proc.returncode
                        err = proc.stderr.strip()
                    except (subprocess.TimeoutExpired, OSError) as exc:
                        rc = -1
                        err = str(exc)
                    if rc != 0:
                        _restore_prev_cfg()
                        raise RuntimeError(f"Gateway reload failed (rc={rc}): {err}")

                probe_base = os.getenv("FERELD_GATEWAY_PROBE_URL", "").strip().rstrip("/")
                if probe_base:
                    class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
                        def redirect_request(self, req, fp, code, msg, headers, newurl):
                            raise urllib.error.HTTPError(req.full_url, code, f"Unexpected gateway redirect ({code}) to {newurl}", headers, fp)

                    hc_path = app.get("healthcheck_path") or "/"
                    if not hc_path.startswith("/"):
                        hc_path = f"/{hc_path}"
                    domain_hdr = str(domain or "localhost")
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
                    expect_dep = os.getenv("FERELD_GATEWAY_PROBE_EXPECT_DEPLOYMENT", "").strip() == "1"
                    probe_ok = False
                    last_err = ""
                    for _ in range(10):
                        try:
                            req = urllib.request.Request(f"{probe_base}{hc_path}", headers={"Host": domain_hdr})
                            with opener.open(req, timeout=2.5) as r:
                                resp_dep = r.headers.get("X-Fereld-Deployment")
                                dep_match = True
                                if deployment_id and (expect_dep or resp_dep is not None):
                                    dep_match = resp_dep == deployment_id
                                if 200 <= r.status < 300 and dep_match:
                                    probe_ok = True
                                    break
                                last_err = f"status={r.status} deployment_header={resp_dep!r} expected={deployment_id!r}"
                        except Exception as exc:
                            last_err = str(exc)
                            time.sleep(0.2)
                    if not probe_ok:
                        _restore_prev_cfg()
                        if reload_cmd:
                            subprocess.run(reload_cmd.split(), capture_output=True, text=True, check=False, timeout=15)
                        raise RuntimeError(f"Gateway traffic probe failed for Host '{domain_hdr}' at {probe_base}{hc_path}: {last_err}")
            finally:
                HACoordinator.release_lease("gateway_config_lock", holder_id=gw_holder)

    @classmethod
    def deploy_app(
        cls,
        app_id: str,
        org_id: str,
        commit_sha: str,
        image_tag: str,
        image_digest: Optional[str] = None,
        branch: str = "main",
        is_preview: bool = False,
        pr_number: Optional[int] = None,
        healthcheck_fn: Optional[Callable[[], bool]] = None,
        deploy_runner: Optional[Callable[[Dict[str, Any]], bool]] = None,
        fence_check: Optional[Callable[[], None]] = None,
        extra_fence_check: Optional[Callable[[], None]] = None,
        run_options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from .ha_coordinator import HACoordinator

        lock_name = f"app_deploy:{app_id}"
        holder = f"{HACoordinator.get_node_id()}:{uuid.uuid4().hex[:8]}"
        with cls._get_app_lock(app_id):
            lease = HACoordinator.try_acquire_or_renew_lease(lock_name, holder_id=holder, ttl_seconds=60.0)
            if not lease["is_leader"]:
                raise RuntimeError(
                    f"Deployment already in progress for app '{app_id}' (held by {lease.get('holder_id')})"
                )
            try:
                def _combined_fence(fc: Callable[[], None]) -> Dict[str, Any]:
                    def _both() -> None:
                        fc()
                        if fence_check:
                            fence_check()
                        if extra_fence_check:
                            extra_fence_check()
                    return cls._deploy_app_locked(
                        app_id=app_id,
                        org_id=org_id,
                        commit_sha=commit_sha,
                        image_tag=image_tag,
                        image_digest=image_digest,
                        branch=branch,
                        is_preview=is_preview,
                        pr_number=pr_number,
                        healthcheck_fn=healthcheck_fn,
                        deploy_runner=deploy_runner,
                        fence_check=_both,
                        run_options=run_options,
                    )

                return cls._execute_with_lease_renewal(
                    lock_name,
                    holder,
                    int(lease["fencing_token"]),
                    _combined_fence,
                )
            finally:
                HACoordinator.release_lease(lock_name, holder_id=holder)

    @classmethod
    def _deploy_app_locked(
        cls,
        app_id: str,
        org_id: str,
        commit_sha: str,
        image_tag: str,
        image_digest: Optional[str] = None,
        branch: str = "main",
        is_preview: bool = False,
        pr_number: Optional[int] = None,
        healthcheck_fn: Optional[Callable[[], bool]] = None,
        deploy_runner: Optional[Callable[[Dict[str, Any]], bool]] = None,
        fence_check: Optional[Callable[[], None]] = None,
        run_options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Records an immutable image-digest deployment, launches the replacement container alongside
        the existing container, verifies healthcheck before cutting over, and fails closed if no
        runtime execution is available.
        """
        checked_image_ref(image_tag)
        if image_digest:
            checked_image_ref(image_digest)
        dep_id = f"dep_{uuid.uuid4().hex[:10]}"
        digest = image_digest or cls.resolve_oci_image_digest(image_tag)
        now = time.time()

        with db_transaction(immediate=True) as (conn, cur):
            cur.execute("SELECT * FROM hosted_apps WHERE app_id = ? AND org_id = ?", (app_id, org_id))
            app_row = cur.fetchone()
            if not app_row:
                raise ValueError("Hosted application not found")
            app = dict(app_row)

            cur.execute(
                """
                INSERT INTO app_deployments (
                    deployment_id, app_id, org_id, commit_sha, branch, image_tag, image_digest,
                    status, build_logs, is_preview, pr_number, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'DEPLOYING', 'Deployment initiated', ?, ?, ?)
                """,
                (dep_id, app_id, org_id, commit_sha, branch, image_tag, digest, 1 if is_preview else 0, pr_number, now),
            )

        runtime_mode = os.getenv("FERELD_HOSTING_RUNTIME", "").strip().lower()
        candidate_name = f"fereld-app-{app_id}-{dep_id}"
        launched = False
        healthy = False

        if deploy_runner is not None:
            launched = bool(deploy_runner({"app": app, "deployment_id": dep_id, "image_tag": image_tag, "image_digest": digest}))
            healthy = launched and (True if healthcheck_fn is None else bool(healthcheck_fn()))
        elif runtime_mode == "docker":
            env_vars = cls.get_environment_variables(app["env_id"], org_id)
            image_ref = cls._immutable_image_ref(image_tag, digest)
            run_res = cls._launch_and_check(candidate_name, image_ref, app, env_vars, run_options, healthcheck_fn)
            launched = bool(run_res.get("ok"))
            if launched:
                healthy = bool(run_res.get("healthy"))
                if healthy:
                    try:
                        if fence_check:
                            fence_check()
                        cls._switch_gateway_traffic(app, candidate_name, run_res.get("host_port"), deployment_id=dep_id)
                        if fence_check:
                            fence_check()
                        cls._retire_other_app_containers(app_id, candidate_name)
                    except Exception:
                        docker_bin = shutil.which("docker")
                        if docker_bin:
                            subprocess.run([docker_bin, "rm", "-f", candidate_name], capture_output=True, check=False, timeout=60)
                        raise
                else:
                    docker_bin = shutil.which("docker")
                    if docker_bin:
                        subprocess.run([docker_bin, "rm", "-f", candidate_name], capture_output=True, check=False, timeout=60)
        else:
            launched = False
            healthy = False

        if fence_check:
            fence_check()
        done_ts = time.time()

        with db_transaction(immediate=True) as (conn, cur):
            if not healthy:
                if not launched and deploy_runner is None and runtime_mode != "docker":
                    reason = "Runtime unavailable: configure FERELD_HOSTING_RUNTIME=docker or supply deploy_runner"
                elif not launched:
                    reason = "Container launch failed; active deployment preserved"
                else:
                    reason = "Healthcheck failed; active deployment preserved"
                cur.execute(
                    "UPDATE app_deployments SET status = 'FAILED', build_logs = ?, completed_at = ? WHERE deployment_id = ?",
                    (reason, done_ts, dep_id),
                )
                cur.execute("SELECT * FROM app_deployments WHERE deployment_id = ?", (dep_id,))
                return dict(cur.fetchone())

            cur.execute(
                "UPDATE app_deployments SET status = 'ACTIVE', build_logs = 'Deployed and verified', completed_at = ? WHERE deployment_id = ?",
                (done_ts, dep_id),
            )
            cur.execute(
                """
                UPDATE hosted_apps
                SET active_deployment_id = ?, active_image_digest = ?, status = 'RUNNING', updated_at = ?
                WHERE app_id = ?
                """,
                (dep_id, digest, done_ts, app_id),
            )
            cur.execute("SELECT * FROM app_deployments WHERE deployment_id = ?", (dep_id,))
            return dict(cur.fetchone())

    @classmethod
    def rollback_app(
        cls,
        app_id: str,
        org_id: str,
        target_deployment_id: str,
        healthcheck_fn: Optional[Callable[[], bool]] = None,
        deploy_runner: Optional[Callable[[Dict[str, Any]], bool]] = None,
        fence_check: Optional[Callable[[], None]] = None,
        run_options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from .ha_coordinator import HACoordinator

        lock_name = f"app_deploy:{app_id}"
        holder = f"{HACoordinator.get_node_id()}:{uuid.uuid4().hex[:8]}"
        with cls._get_app_lock(app_id):
            lease = HACoordinator.try_acquire_or_renew_lease(lock_name, holder_id=holder, ttl_seconds=60.0)
            if not lease["is_leader"]:
                raise RuntimeError(
                    f"Rollback/deployment already in progress for app '{app_id}' (held by {lease.get('holder_id')})"
                )
            try:
                return cls._execute_with_lease_renewal(
                    lock_name,
                    holder,
                    int(lease["fencing_token"]),
                    lambda fc: cls._rollback_app_locked(
                        app_id=app_id,
                        org_id=org_id,
                        target_deployment_id=target_deployment_id,
                        healthcheck_fn=healthcheck_fn,
                        deploy_runner=deploy_runner,
                        fence_check=fc,
                        run_options=run_options,
                    ),
                )
            finally:
                HACoordinator.release_lease(lock_name, holder_id=holder)

    @classmethod
    def _rollback_app_locked(
        cls,
        app_id: str,
        org_id: str,
        target_deployment_id: str,
        healthcheck_fn: Optional[Callable[[], bool]] = None,
        deploy_runner: Optional[Callable[[Dict[str, Any]], bool]] = None,
        fence_check: Optional[Callable[[], None]] = None,
        run_options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Atomically rolls back a hosted app to a previously verified immutable OCI image digest and verifies health."""
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "SELECT * FROM app_deployments WHERE deployment_id = ? AND app_id = ? AND org_id = ? AND status IN ('ACTIVE', 'SUPERSEDED')",
                (target_deployment_id, app_id, org_id),
            )
            target_row = cur.fetchone()
            if not target_row:
                raise ValueError("Target verified deployment not found")
            target = dict(target_row)
            cur.execute("SELECT * FROM hosted_apps WHERE app_id = ? AND org_id = ?", (app_id, org_id))
            app = dict(cur.fetchone())

        rb_id = f"dep_{uuid.uuid4().hex[:10]}"
        candidate_name = f"fereld-app-{app_id}-{rb_id}"
        runtime_mode = os.getenv("FERELD_HOSTING_RUNTIME", "").strip().lower()
        redeployed = False

        if deploy_runner is not None:
            redeployed = bool(
                deploy_runner({
                    "app": app,
                    "deployment_id": target_deployment_id,
                    "image_tag": target["image_tag"],
                    "image_digest": target["image_digest"],
                    "rollback": True,
                })
            )
            if redeployed and healthcheck_fn is not None:
                redeployed = bool(healthcheck_fn())
        elif runtime_mode == "docker":
            env_vars = cls.get_environment_variables(app["env_id"], org_id)
            immutable_ref = cls._immutable_image_ref(target["image_tag"], target["image_digest"])
            run_res = cls._launch_and_check(candidate_name, immutable_ref, app, env_vars, run_options, healthcheck_fn)
            if run_res.get("ok"):
                redeployed = bool(run_res.get("healthy"))
                if redeployed:
                    try:
                        if fence_check:
                            fence_check()
                        cls._switch_gateway_traffic(app, candidate_name, run_res.get("host_port"), deployment_id=rb_id)
                        if fence_check:
                            fence_check()
                        cls._retire_other_app_containers(app_id, candidate_name)
                    except Exception:
                        docker_bin = shutil.which("docker")
                        if docker_bin:
                            subprocess.run([docker_bin, "rm", "-f", candidate_name], capture_output=True, check=False, timeout=60)
                        raise
                else:
                    docker_bin = shutil.which("docker")
                    if docker_bin:
                        subprocess.run([docker_bin, "rm", "-f", candidate_name], capture_output=True, check=False, timeout=60)

        if not redeployed:
            raise RuntimeError(f"Rollback container redeployment failed for {app_id} -> {target['image_digest']}")
        if fence_check:
            fence_check()

        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                INSERT INTO app_deployments (
                    deployment_id, app_id, org_id, commit_sha, branch, image_tag, image_digest,
                    status, build_logs, rollback_from_id, created_at, completed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?)
                """,
                (
                    rb_id,
                    app_id,
                    org_id,
                    target["commit_sha"],
                    target["branch"],
                    target["image_tag"],
                    target["image_digest"],
                    f"Rolled back and redeployed immutable digest {target['image_digest']}",
                    target_deployment_id,
                    now,
                    now,
                ),
            )
            cur.execute(
                "UPDATE hosted_apps SET active_deployment_id = ?, active_image_digest = ?, status = 'RUNNING', updated_at = ? WHERE app_id = ?",
                (rb_id, target["image_digest"], now, app_id),
            )
            cur.execute("SELECT * FROM hosted_apps WHERE app_id = ?", (app_id,))
            return dict(cur.fetchone())
