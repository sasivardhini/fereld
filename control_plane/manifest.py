"""Applies, inspects, rolls back and tears down `fereld.yaml` stacks."""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import manifest_runtime
from .manifest_inspect import (
    TORN_DOWN,
    _apply_complete,
    _inspect_services,
    _is_data_bearing,
    _manifest_spec_hash,
    _new_component,
    _ordered_names,
    _summarize,
    compute_stack_status,
    manifest_drift,
)
from .manifest_runtime import (
    _latest_revision,
    _load_deployment_row,
    _query_one,
    attach_stack_network,
    build_run_options,
    managed_service_connection,
    stack_network,
    stack_network_name,
    stack_volume_name,
)
from .manifest_schema import (
    parse_manifest,
    plan_manifest,
)
from .stack_templates import STACK_TEMPLATES

__all__ = [
    "STACK_TEMPLATES",
    "ManifestApplyError",
    "ManifestFenceLost",
    "managed_service_connection",
    "manifest_drift",
    "parse_manifest",
    "plan_manifest",
    "reconcile_manifest",
    "rollback_manifest",
    "stack_network_name",
    "standalone_service_connection",
    "teardown_manifest",
]

log = logging.getLogger("fereld.manifest")
LEASE_TTL_S = 60.0


class ManifestFenceLost(RuntimeError):
    """The reconciliation lease or its fencing token was lost: no further side effects or state commits are allowed."""


class ManifestApplyError(RuntimeError):
    """A manifest apply failed part-way. ``report`` records what was applied, what failed and what is still pending."""

    def __init__(self, message: str, report: Dict[str, Any]):
        super().__init__(message)
        self.report = report


# ---------------------------------------------------------------------------
# Runtime inspection helpers (Docker, hosting tables, inference endpoints)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Side-effecting helpers
# ---------------------------------------------------------------------------

def _cleanup_removed_service(org_id: str, svc_record: Dict[str, Any], *, failed_attempt: bool = False,
                             force_data: bool = False) -> Dict[str, Any]:
    """Stops/removes a stateless component's runtime and marks its DB record.

    Data-bearing components (databases, vector stores, object storage, apps with volumes) are NEVER removed
    here: they are returned as ``{"action": "retained"}`` so the caller preserves and reports them. The only
    exception is ``failed_attempt=True``: the container of a managed service whose provisioning in this very run
    never became healthy is removed (its named volume is kept; volumes are never deleted).
    """
    import shutil
    import subprocess

    from .db_backend import db_transaction

    if not force_data and (svc_record.get("retained") or (not failed_attempt and _is_data_bearing(org_id, svc_record))):
        return {"action": "retained", "reason": "data-bearing service preserved; remove it manually if intended"}

    kind = svc_record.get("kind")
    docker_bin = shutil.which("docker")
    if kind in ("app", "worker") and svc_record.get("app_id"):
        app_id = svc_record["app_id"]
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute("UPDATE app_deployments SET status = 'STOPPED' WHERE app_id = ? AND org_id = ?", (app_id, org_id))
            cur.execute("UPDATE hosted_apps SET status = 'REMOVED' WHERE app_id = ? AND org_id = ?", (app_id, org_id))
        if docker_bin:
            ps = subprocess.run([docker_bin, "ps", "-a", "-q", "--filter", f"name={app_id}"], capture_output=True, text=True, check=False, timeout=60)
            for cid in (ps.stdout or "").splitlines():
                if cid.strip():
                    subprocess.run([docker_bin, "rm", "-f", cid.strip()], capture_output=True, check=False, timeout=60)
        return {"action": "removed"}
    if kind == "inference" and svc_record.get("process_id"):
        from .agent_platform import InferenceEngineAdapter
        try:
            InferenceEngineAdapter.stop_local_server(svc_record["process_id"])
        except Exception:
            log.warning("Could not stop inference server %s", svc_record["process_id"], exc_info=True)
        return {"action": "stopped"}
    if kind == "managed_service" and svc_record.get("service_id"):
        svc_id = svc_record["service_id"]
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "UPDATE managed_services SET status = ? WHERE service_id = ? AND org_id = ?",
                ("FAILED" if failed_attempt else "REMOVED", svc_id, org_id),
            )
        if docker_bin:
            ps = subprocess.run([docker_bin, "ps", "-a", "-q", "--filter", f"name={svc_id}"], capture_output=True, text=True, check=False, timeout=60)
            for cid in (ps.stdout or "").splitlines():
                if cid.strip():
                    # No `-v`: named data volumes survive container removal.
                    subprocess.run([docker_bin, "rm", "-f", cid.strip()], capture_output=True, check=False, timeout=60)
        return {"action": "removed"}
    return {"action": "noop"}


def _was_retained(result: Any) -> bool:
    return isinstance(result, dict) and result.get("action") == "retained"


def _retained_key(services: Dict[str, Any], name: str, rec: Dict[str, Any]) -> str:
    if name not in services:
        return name
    ident = rec.get("service_id") or rec.get("app_id") or "prev"
    return f"{name}.retained.{ident}"


def _target_image(action: Dict[str, Any]) -> str:
    return str(action.get("image") or ("python:3.10-slim" if str(action.get("runtime")).lower() == "python" else f"{action.get('runtime')}:latest"))


def _reusable(prev: Optional[Dict[str, Any]], action: Dict[str, Any], forced: bool) -> bool:
    """True when the recorded component already satisfies `action` and needs no side effect."""
    if not prev or forced or prev.get("apply_state", "applied") not in ("applied", "retained"):
        return False
    kind = action["kind"]
    if kind == "managed_service":
        return (
            prev.get("kind", "managed_service") == "managed_service"
            and bool(prev.get("service_id"))
            and prev.get("template") == action["template"]
            and prev.get("status") in ("RUNNING", "ACTIVE")
        )
    if kind == "inference":
        return (
            prev.get("kind") == "inference"
            and prev.get("engine") == action["engine"]
            and prev.get("model") == action.get("model")
            and prev.get("status") == "ACTIVE"
        )
    return (
        prev.get("kind", kind) == kind
        and bool(prev.get("app_id"))
        and prev.get("image") == _target_image(action)
        and int(prev.get("port") or 8080) == int(action.get("port") or 8080)
        and prev.get("config") == action.get("config")
    )


def _same_instance(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    for key in ("service_id", "app_id", "process_id"):
        if a.get(key) or b.get(key):
            return a.get(key) == b.get(key)
    return True


def _find_or_create_project(org_id: str, name: str) -> Tuple[str, str]:
    """Reuses the project a previous (failed) first apply of this stack created instead of duplicating it."""
    from .hosting import HostingPlatform

    proj = _query_one(
        "SELECT project_id FROM projects WHERE org_id = ? AND name = ? AND description = ? ORDER BY created_at ASC LIMIT 1",
        (org_id, name, "Managed by fereld manifest"),
    )
    if proj:
        env = _query_one(
            "SELECT env_id FROM environments WHERE project_id = ? AND org_id = ? AND name = 'production' ORDER BY created_at ASC LIMIT 1",
            (proj["project_id"], org_id),
        )
        if env:
            return proj["project_id"], env["env_id"]
    created = HostingPlatform.create_project(org_id, name, description="Managed by fereld manifest")
    return created["project_id"], created["default_env_id"]


def _commit_state(
    org_id: str,
    name: str,
    project_id: str,
    env_id: str,
    spec_hash: str,
    policies: Dict[str, Any],
    services: Dict[str, Any],
    order: List[str],
    status: str,
    fencing_token: int,
    push_revision: Optional[Dict[str, Any]] = None,
    delete_revision_id: Optional[str] = None,
) -> None:
    """Fenced upsert of the stack state; a writer holding an older fencing token is rejected."""
    import json
    import time
    import uuid

    from .db_backend import db_transaction

    now = time.time()
    with db_transaction(immediate=True) as (_conn, cur):
        cur.execute(
            """
            INSERT INTO manifest_deployments (org_id, name, project_id, env_id, spec_hash, policies_json, services_json, order_json, status, fencing_token, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (org_id, name) DO UPDATE SET
                spec_hash = EXCLUDED.spec_hash,
                policies_json = EXCLUDED.policies_json,
                services_json = EXCLUDED.services_json,
                order_json = EXCLUDED.order_json,
                status = EXCLUDED.status,
                fencing_token = EXCLUDED.fencing_token,
                updated_at = EXCLUDED.updated_at
            WHERE manifest_deployments.fencing_token <= EXCLUDED.fencing_token
            """,
            (org_id, name, project_id, env_id, spec_hash, json.dumps(policies), json.dumps(services), json.dumps(order), status, fencing_token, now),
        )
        if cur.rowcount == 0:
            raise RuntimeError(f"Stale manifest fencing token {fencing_token} rejected for '{name}'")
        if push_revision:
            cur.execute(
                """
                INSERT INTO manifest_revisions (revision_id, org_id, name, spec_hash, services_json, order_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"mrev_{uuid.uuid4().hex[:12]}",
                    org_id,
                    name,
                    push_revision["spec_hash"],
                    push_revision["services_json"],
                    push_revision["order_json"],
                    now,
                ),
            )
        if delete_revision_id:
            cur.execute("DELETE FROM manifest_revisions WHERE revision_id = ?", (delete_revision_id,))


def _persist_status(org_id: str, name: str, status: str, fencing_token: int) -> None:
    import time

    from .db_backend import db_transaction

    with db_transaction(immediate=True) as (_conn, cur):
        cur.execute(
            "UPDATE manifest_deployments SET status = ?, fencing_token = ?, updated_at = ? WHERE org_id = ? AND name = ? AND fencing_token <= ?",
            (status, fencing_token, time.time(), org_id, name, fencing_token),
        )
        if cur.rowcount == 0:
            raise RuntimeError(f"Stale manifest fencing token {fencing_token} rejected for '{name}'")


def _restore_services(
    org_id: str,
    stack: str,
    current_services: Dict[str, Any],
    target_services: Dict[str, Any],
    fence: Callable[[], None],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Brings runtime back to `target_services` (a recorded revision). Returns (restored_services, retained)."""
    from .hosting import HostingPlatform

    restored: Dict[str, Any] = {}
    for sname, prev_svc in target_services.items():
        fence()
        if prev_svc.get("kind") in ("app", "worker") and prev_svc.get("app_id") and prev_svc.get("deployment_id") and not prev_svc.get("retained"):
            rb = HostingPlatform.rollback_app(prev_svc["app_id"], org_id, prev_svc["deployment_id"], fence_check=fence,
                                              run_options=build_run_options(org_id, stack, sname, prev_svc.get("config"), target_services))
            restored[sname] = {
                **prev_svc,
                "status": "ACTIVE",
                "apply_state": "applied",
                "deployment_id": rb.get("active_deployment_id") or rb.get("deployment_id") or prev_svc["deployment_id"],
            }
        else:
            restored[sname] = prev_svc

    retained: Dict[str, Any] = {}
    for cur_name, cur_svc in current_services.items():
        target = target_services.get(cur_name)
        if target is not None and _same_instance(cur_svc, target):
            continue
        if cur_svc.get("apply_state") in ("pending", "failed") and not (cur_svc.get("service_id") or cur_svc.get("app_id") or cur_svc.get("process_id")):
            continue  # never provisioned: nothing to compensate
        fence()
        if cur_svc.get("retained"):
            res: Any = {"action": "retained"}
        else:
            res = _cleanup_removed_service(org_id, cur_svc)
        if _was_retained(res):
            key = _retained_key(restored, cur_name, cur_svc)
            retained[key] = {**cur_svc, "retained": True, "apply_state": "retained"}
    restored.update(retained)
    return restored, retained


def _compensate_run(org_id: str, stack: str, touched: List[Dict[str, Any]], fence: Callable[[], None]) -> Dict[str, Any]:
    """Undoes the side effects of one failed apply in reverse order. Data-bearing services are retained."""
    from .hosting import HostingPlatform

    compensated: List[Dict[str, Any]] = []
    retained: List[Tuple[str, Dict[str, Any]]] = []
    restored_deployments: Dict[str, str] = {}
    errors: List[Dict[str, Any]] = []
    for item in reversed(touched):
        fence()
        sname, rec, prev = item["service"], item["rec"], item.get("prev") or {}
        kind = rec.get("kind")
        try:
            if kind in ("app", "worker"):
                if item["created"]:
                    res = _cleanup_removed_service(org_id, rec)
                    compensated.append({"service": sname, "action": res.get("action") if isinstance(res, dict) else "removed"})
                elif prev.get("deployment_id") and prev["deployment_id"] != rec.get("deployment_id"):
                    rb = HostingPlatform.rollback_app(rec["app_id"], org_id, prev["deployment_id"], fence_check=fence,
                                                      run_options=build_run_options(org_id, stack, sname, prev.get("config")))
                    dep_id = rb.get("active_deployment_id") or rb.get("deployment_id") or prev["deployment_id"]
                    restored_deployments[sname] = dep_id
                    compensated.append({"service": sname, "action": "rolled_back", "deployment_id": dep_id})
            elif item["created"]:
                res = _cleanup_removed_service(org_id, rec)
                if _was_retained(res):
                    retained.append((sname, rec))
                    compensated.append({"service": sname, "action": "retained", "reason": res.get("reason")})
                else:
                    compensated.append({"service": sname, "action": res.get("action") if isinstance(res, dict) else "removed"})
        except ManifestFenceLost:
            raise
        except Exception as exc:
            log.warning("Compensating action failed for manifest component %s", sname, exc_info=True)
            errors.append({"service": sname, "error": str(exc)})
    return {"compensated": compensated, "retained": retained, "restored_deployments": restored_deployments, "errors": errors}


def _make_fence(lease_name: str, holder: str, fencing_token: int) -> Callable[[], None]:
    from .ha_coordinator import HACoordinator

    def _fence() -> None:
        res = HACoordinator.try_acquire_or_renew_lease(lease_name, holder_id=holder, ttl_seconds=LEASE_TTL_S)
        if not res.get("is_leader") or int(res.get("fencing_token", -1)) != int(fencing_token):
            raise ManifestFenceLost(f"Lost reconciliation lease for manifest '{lease_name.rsplit(':', 1)[-1]}' (fencing token {fencing_token})")

    return _fence


def _keep_lease(lease_name: str, holder: str, fencing_token: int) -> Callable[[], None]:
    """Renews the lease in the background, since one step (an image pull, a database start) can outlast it.

    Returns a function that stops renewing. A lost lease is not hidden: the next fence check still raises.
    """
    from .ha_coordinator import HACoordinator

    stopped = threading.Event()

    def _renew() -> None:
        while not stopped.wait(LEASE_TTL_S / 4):
            try:
                res = HACoordinator.try_acquire_or_renew_lease(lease_name, holder_id=holder, ttl_seconds=LEASE_TTL_S)
            except Exception:
                log.warning("Could not renew lease %s, will retry", lease_name, exc_info=True)
                continue
            if not res.get("is_leader") or int(res.get("fencing_token", -1)) != fencing_token:
                return

    thread = threading.Thread(target=_renew, name="manifest-lease", daemon=True)
    thread.start()

    def _stop() -> None:
        stopped.set()
        thread.join()  # a renewal after the release would take the lease again

    return _stop


# ---------------------------------------------------------------------------
# Reconciler
# ---------------------------------------------------------------------------

def reconcile_manifest(
    org_id: str,
    manifest: Dict[str, Any],
    *,
    repair: bool = False,
    rollback_on_failure: bool = False,
) -> Dict[str, Any]:
    """Idempotently reconciles a manifest under a fenced lease.

    - Re-running an unchanged, fully applied manifest is a no-op that reports live status.
    - A failed apply keeps (and records) the components that were applied; re-running resumes from there
      without duplicating containers. With ``rollback_on_failure`` the run's side effects are compensated
      instead and the stack returns to its last healthy revision.
    - ``repair`` redeploys drifted/missing/unhealthy *stateless* components; data-bearing ones are only reported.
    - Data-bearing services are never removed implicitly (removed from the manifest -> retained and reported).
    """
    import json
    import os
    import uuid

    from .ha_coordinator import HACoordinator
    from .hosting import HostingPlatform

    plan = plan_manifest(manifest)
    for action in plan["actions"]:
        if action["kind"] in ("app", "worker"):
            if action["kind"] == "app" and not action.get("image"):
                hint = (" (`build:` is not executed by manifest deploys: build and push the image, then set 'image')"
                        if action.get("build") else "")
                raise NotImplementedError(f"App service '{action['service']}' requires an explicit 'image' for live manifest reconciliation{hint}")
            if os.getenv("FERELD_HOSTING_RUNTIME", "").strip().lower() != "docker":
                raise NotImplementedError(f"FERELD_HOSTING_RUNTIME=docker is required for live {action['kind']} manifest deployment")

    name = manifest["name"]
    lease_name = f"manifest:{org_id}:{name}"
    holder = f"manifest:{HACoordinator.get_node_id()}:{uuid.uuid4().hex[:8]}"
    lease = HACoordinator.try_acquire_or_renew_lease(lease_name, holder_id=holder, ttl_seconds=LEASE_TTL_S)
    if not lease.get("is_leader"):
        raise RuntimeError(f"Manifest '{name}' is currently being reconciled by another worker")
    fencing_token = int(lease["fencing_token"])
    _fence = _make_fence(lease_name, holder, fencing_token)
    stop_renewing = _keep_lease(lease_name, holder, fencing_token)

    try:
        spec_hash = _manifest_spec_hash(plan, manifest["policies"])
        existing_row = _load_deployment_row(org_id, name)
        prior_services: Dict[str, Any] = json.loads(existing_row.get("services_json") or "{}") if existing_row else {}
        prior_complete = _apply_complete(prior_services)
        torn_down = existing_row.get("status") == TORN_DOWN if existing_row else False
        same_spec = bool(existing_row) and existing_row.get("spec_hash") == spec_hash and not torn_down

        def _public(services: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
            return ({k: v for k, v in services.items() if not v.get("retained")}, {k: v for k, v in services.items() if v.get("retained")})

        def _noop_response(components: List[Dict[str, Any]], extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            status = compute_stack_status(components, True)
            if status != existing_row.get("status"):
                _fence()
                _persist_status(org_id, name, status, fencing_token)
            services, retained = _public(prior_services)
            out = {
                "dry_run": False,
                "idempotent_noop": True,
                "name": name,
                "project_id": existing_row["project_id"],
                "env_id": existing_row["env_id"],
                "policies": json.loads(existing_row["policies_json"]),
                "services": services,
                "retained_services": retained,
                "order": json.loads(existing_row["order_json"]),
                "spec_hash": spec_hash,
                "status": status,
                "drift_summary": _summarize([c for c in components if not c["retained"]]),
            }
            if status != "ACTIVE":
                out["hint"] = "Live state differs from the applied revision; run `fereld drift` for details or deploy with --repair"
            out.update(extra or {})
            return out

        # 0. Containers recorded before stack networks existed (or detached by hand) rejoin the stack network.
        #    `docker network connect` does not restart anything, so this is safe for data-bearing services too.
        if prior_services and os.getenv("FERELD_HOSTING_RUNTIME", "").strip().lower() == "docker":
            _fence()
            attach_stack_network(org_id, name, prior_services)

        # 1. Repair planning: which recorded components are drifted, and may we touch them?
        force: set = set()
        manual_actions: List[Dict[str, Any]] = []
        if repair and prior_services:
            planned = {a["service"] for a in plan["actions"]}
            for comp in _inspect_services(org_id, {k: v for k, v in prior_services.items() if k in planned}, plan["order"], name):
                if comp["state"] not in ("missing", "unhealthy", "drifted"):
                    continue
                if comp["repairable"]:
                    force.add(comp["component"])
                else:
                    manual_actions.append({
                        "component": comp["component"],
                        "state": comp["state"],
                        "data_bearing": comp["data_bearing"],
                        "diffs": comp["diffs"],
                        "reason": (
                            "data-bearing component: Fereld never recreates, replaces or restarts it automatically; "
                            "inspect its container and volume and fix it manually"
                            if comp["data_bearing"]
                            else "drift cannot be fixed by redeploying (e.g. model not pulled on the engine)"
                        ),
                    })

        if same_spec and prior_complete and not force:
            reused = {k: v for k, v in prior_services.items()}
            components = _inspect_services(org_id, reused, json.loads(existing_row.get("order_json") or "[]"), name)
            extra = {"repair": {"repaired": [], "manual_actions": manual_actions}} if repair else None
            return _noop_response(components, extra)

        if existing_row.get("project_id"):
            project_id, env_id = existing_row["project_id"], existing_row["env_id"]
        else:
            project_id, env_id = _find_or_create_project(org_id, name)

        new_services: Dict[str, Any] = {}
        readopted: List[str] = []  # retained data services (e.g. kept by a teardown) taken back into the stack
        touched: List[Dict[str, Any]] = []
        replaced: List[Tuple[str, Dict[str, Any]]] = []
        current: Optional[str] = None
        inflight: Dict[str, Any] = {}
        try:
            for action in plan["actions"]:
                sname = action["service"]
                current, inflight = sname, {}
                prev = prior_services.get(sname)
                required = action.get("required", True) is not False
                _fence()
                if _reusable(prev, action, sname in force):
                    rec = {k: v for k, v in prev.items() if k not in ("retained", "pending_removal", "apply_error", "desired")}
                    if prev.get("retained"):
                        readopted.append(sname)
                elif action["kind"] == "managed_service":
                    res = HostingPlatform.provision_managed_service(org_id, project_id, env_id, action["template"], sname,
                                                                    network=stack_network(org_id, name, sname))
                    rec = {"kind": "managed_service", "service_id": res["service_id"], "template": action["template"], "status": res["status"]}
                    inflight["created"] = rec
                    if res.get("status") not in ("RUNNING", "ACTIVE"):
                        raise RuntimeError(f"Manifest managed service '{sname}' provisioning failed with status: {res.get('status')}"
                                           + (f": {res['error']}" if res.get("error") else ""))
                    touched.append({"service": sname, "created": True, "prev": prev, "rec": rec})
                    if prev and prev.get("service_id") and prev["service_id"] != rec["service_id"]:
                        replaced.append((sname, prev))
                elif action["kind"] == "inference":
                    from .agent_platform import InferenceEngineAdapter

                    key = str(action["engine"]).strip().lower().replace("-", "_")
                    probed = InferenceEngineAdapter.probe_engines().get(key) or {}
                    endpoint = probed.get("endpoint")
                    process_id = None
                    if endpoint and InferenceEngineAdapter.check_server_health(endpoint, timeout=2.0):
                        pass
                    elif key in ("ollama", "llama_cpp") and probed.get("installed"):
                        started = InferenceEngineAdapter.start_local_server(
                            key,
                            model_path=str(action.get("model") or ""),
                            port=int(action.get("port") or 11435),
                        )
                        endpoint = started["endpoint"]
                        process_id = started["process_id"]
                    else:
                        raise RuntimeError(f"Inference service '{sname}' ({action['engine']}) has no healthy endpoint or installed local runtime")
                    rec = {
                        "kind": "inference",
                        "engine": action["engine"],
                        "model": action.get("model"),
                        "endpoint": endpoint,
                        "process_id": process_id,
                        "status": "ACTIVE",
                    }
                    touched.append({"service": sname, "created": bool(process_id), "prev": prev, "rec": rec})
                    if prev and prev.get("process_id") and prev["process_id"] != process_id:
                        replaced.append((sname, prev))
                else:  # app / worker
                    target_image = _target_image(action)
                    target_port = int(action.get("port") or 8080)
                    if prev and prev.get("app_id"):
                        app_id = prev["app_id"]  # resume / update in place: never create a second app
                        created = prev.get("apply_state") == "failed" and not prev.get("deployment_id")
                    else:
                        app = HostingPlatform.create_app(org_id, project_id, env_id, sname, port=target_port)
                        app_id = app["app_id"]
                        created = True
                    inflight["app_id"] = app_id
                    inflight["app_created"] = created
                    run_options = build_run_options(org_id, name, sname, action.get("config"), {**prior_services, **new_services})
                    _fence()
                    dep = HostingPlatform.deploy_app(app_id, org_id, f"manifest-{name}", target_image, fence_check=_fence, run_options=run_options)
                    if dep.get("status") != "ACTIVE":
                        raise RuntimeError(f"Manifest {action['kind']} '{sname}' deployment failed: {dep.get('error') or dep.get('build_logs') or dep.get('status')}")
                    rec = {
                        "kind": action["kind"],
                        "app_id": app_id,
                        "deployment_id": dep["deployment_id"],
                        "image": target_image,
                        "port": target_port,
                        "status": dep["status"],
                    }
                    if action["kind"] == "worker":
                        rec["runtime"] = action["runtime"]
                        rec["cpu"] = action.get("cpu", 1)
                    if action.get("config"):
                        rec["config"] = action["config"]  # names/keys only: secret values are never recorded
                    touched.append({"service": sname, "created": created, "prev": prev, "rec": rec})
                rec["required"] = required
                rec["apply_state"] = "applied"
                new_services[sname] = rec
            current = None
        except ManifestFenceLost:
            raise  # another holder owns the stack now: no compensation, no state commit
        except Exception as exc:
            error = str(exc)
            failed_name = current
            created_attempt = inflight.get("created")
            if created_attempt is not None:
                _fence()
                try:
                    _cleanup_removed_service(org_id, created_attempt, failed_attempt=True)
                except ManifestFenceLost:
                    raise
                except Exception:
                    log.warning("Could not clean up the failed attempt of manifest component %s", failed_name, exc_info=True)

            touched_names = [t["service"] for t in touched]
            report: Dict[str, Any] = {
                "name": name,
                "status": "FAILED",
                "error": error,
                "failed_component": failed_name,
                "applied": touched_names,
                "reused": [n for n in new_services if n not in touched_names],
                "pending": [],
                "rolled_back": False,
                "retained_services": [],
                "fencing_token": fencing_token,
            }
            if rollback_on_failure:
                if inflight.get("app_created") and inflight.get("app_id"):
                    # The failing app was created in this run and never became active: drop its record too.
                    touched.append({"service": failed_name, "created": True, "prev": None,
                                    "rec": {"kind": "app", "app_id": inflight["app_id"]}})
                report["rollback"] = _rollback_after_failure(
                    org_id, name, existing_row, prior_services, prior_complete, touched, project_id, env_id,
                    manifest["policies"], fencing_token, _fence,
                )
                report["rolled_back"] = True
                report["status"] = report["rollback"]["status"]
                report["retained_services"] = report["rollback"]["retained_services"]
            else:
                partial: Dict[str, Any] = dict(new_services)
                reached = False
                for action in plan["actions"]:
                    sname = action["service"]
                    if sname == failed_name:
                        reached = True
                        base = dict(prior_services.get(sname) or {})
                        rec = {**base, "kind": action["kind"], "apply_state": "failed", "apply_error": error[:500], "desired": action}
                        if action["kind"] == "managed_service":
                            rec.setdefault("template", action["template"])
                            if not base.get("service_id"):
                                rec["status"] = "FAILED"
                        elif action["kind"] in ("app", "worker") and inflight.get("app_id"):
                            rec["app_id"] = inflight["app_id"]
                        rec["required"] = action.get("required", True) is not False
                        partial[sname] = rec
                    elif reached:
                        prev = prior_services.get(sname)
                        if _reusable(prev, action, sname in force):
                            partial[sname] = prev
                        else:
                            partial[sname] = {**(prev or {"kind": action["kind"]}), "apply_state": "pending", "desired": action,
                                              "required": action.get("required", True) is not False}
                            report["pending"].append(sname)
                for old_name, old_svc in prior_services.items():
                    if old_name not in partial:
                        partial[old_name] = old_svc if old_svc.get("retained") else {**old_svc, "pending_removal": True}
                if existing_row or new_services or inflight.get("app_id"):  # anything with an id must be resumable
                    push = existing_row if (existing_row and prior_complete and prior_services and not same_spec and not torn_down) else None
                    _fence()
                    _commit_state(org_id, name, project_id, env_id, spec_hash, manifest["policies"], partial, plan["order"],
                                  "FAILED", fencing_token, push_revision=push)
                    report["recorded"] = True
                    report["hint"] = "Fix the cause and re-run `fereld deploy` to resume, or deploy with --rollback-on-failure"
                else:
                    report["recorded"] = False
            raise ManifestApplyError(error, report) from exc

        # 2. Remove services dropped from the manifest and instances superseded in this run (stateless only).
        retained: Dict[str, Any] = {}
        removed: List[str] = []
        for old_name, old_svc in [(n, s) for n, s in prior_services.items() if n not in new_services] + replaced:
            if old_svc.get("retained"):
                res: Any = {"action": "retained"}
            else:
                _fence()
                res = _cleanup_removed_service(org_id, old_svc)
            if _was_retained(res):
                key = _retained_key({**new_services, **retained}, old_name, old_svc)
                retained[key] = {**{k: v for k, v in old_svc.items() if k != "pending_removal"}, "retained": True, "apply_state": "retained"}
            else:
                removed.append(old_name)

        # 3. Status: components touched in this run were verified by the platform; re-check the reused ones live.
        touched_names = {t["service"] for t in touched}
        components = _inspect_services(org_id, {k: v for k, v in new_services.items() if k not in touched_names}, plan["order"], name)
        for t in touched:
            comp = _new_component(t["service"], new_services[t["service"]])
            comp["running"] = comp["healthy"] = True
            comp["notes"].append("verified healthy at apply time")
            components.append(comp)
        status = compute_stack_status(components, True)

        final_services = {**new_services, **retained}
        push = existing_row if (existing_row and prior_complete and prior_services and not same_spec and not torn_down) else None
        _fence()
        _commit_state(org_id, name, project_id, env_id, spec_hash, manifest["policies"], final_services, plan["order"],
                      status, fencing_token, push_revision=push)
        out: Dict[str, Any] = {
            "dry_run": False,
            "idempotent_noop": False,
            "name": name,
            "project_id": project_id,
            "env_id": env_id,
            "policies": manifest["policies"],
            "services": new_services,
            "retained_services": retained,
            "removed_services": removed,
            "applied": [t["service"] for t in touched],
            "resumed": bool(existing_row) and not prior_complete,
            "readopted": readopted,
            "redeployed_after_teardown": torn_down,
            "order": plan["order"],
            "spec_hash": spec_hash,
            "fencing_token": fencing_token,
            "status": status,
            "drift_summary": _summarize(components),
        }
        build_ignored = [a["service"] for a in plan["actions"] if a.get("build") and a.get("image")]
        if build_ignored:
            out["warnings"] = [f"service '{n}': `build:` was not executed; the declared image was deployed" for n in build_ignored]
        if repair:
            out["repair"] = {"repaired": sorted(force & touched_names), "manual_actions": manual_actions}
        return out
    finally:
        stop_renewing()
        HACoordinator.release_lease(lease_name, holder_id=holder)


def _rollback_after_failure(
    org_id: str,
    name: str,
    existing_row: Dict[str, Any],
    prior_services: Dict[str, Any],
    prior_complete: bool,
    touched: List[Dict[str, Any]],
    project_id: str,
    env_id: str,
    policies: Dict[str, Any],
    fencing_token: int,
    fence: Callable[[], None],
) -> Dict[str, Any]:
    """Compensates a failed run and returns the stack to its last healthy (fully applied) revision."""
    import json

    comp = _compensate_run(org_id, name, touched, fence)
    services = {k: dict(v) for k, v in prior_services.items()}
    for sname, dep_id in comp["restored_deployments"].items():
        if sname in services:
            services[sname]["deployment_id"] = dep_id
    for sname, rec in comp["retained"]:
        key = _retained_key(services, sname, rec)
        services[key] = {**rec, "retained": True, "apply_state": "retained"}

    result: Dict[str, Any] = {
        "compensated": comp["compensated"],
        "errors": comp["errors"],
        "retained_services": [k for k, v in services.items() if v.get("retained")],
    }
    if existing_row and prior_complete:
        # A failed redeploy of a torn-down stack returns it to TORN_DOWN (not a no-op-able ROLLED_BACK).
        back_to = TORN_DOWN if existing_row.get("status") == TORN_DOWN else "ROLLED_BACK"
        fence()
        _commit_state(org_id, name, project_id, env_id, existing_row["spec_hash"], json.loads(existing_row["policies_json"]),
                      services, json.loads(existing_row["order_json"]), back_to, fencing_token)
        result.update({"status": back_to, "restored_spec_hash": existing_row["spec_hash"]})
        return result
    rev = _latest_revision(org_id, name) if existing_row else {}
    if rev:
        restored, _retained = _restore_services(org_id, name, services, json.loads(rev["services_json"] or "{}"), fence)
        fence()
        _commit_state(org_id, name, project_id, env_id, rev["spec_hash"], json.loads(existing_row["policies_json"]),
                      restored, json.loads(rev["order_json"]), "ROLLED_BACK", fencing_token, delete_revision_id=rev["revision_id"])
        result.update({
            "status": "ROLLED_BACK",
            "restored_spec_hash": rev["spec_hash"],
            "retained_services": [k for k, v in restored.items() if v.get("retained")],
        })
        return result
    if existing_row:
        fence()
        _commit_state(org_id, name, project_id, env_id, existing_row["spec_hash"], json.loads(existing_row["policies_json"]),
                      services, json.loads(existing_row["order_json"]), "FAILED", fencing_token)
        result.update({"status": "FAILED", "note": "no healthy revision recorded; this run's changes were compensated"})
        return result
    if services:  # first apply: only retained data-bearing services remain; keep tracking them
        fence()
        _commit_state(org_id, name, project_id, env_id, "", policies, services, [], "ROLLED_BACK", fencing_token)
    result.update({"status": "ROLLED_BACK", "note": "first apply rolled back; no previous revision exists"})
    return result


def rollback_manifest(org_id: str, name: str) -> Optional[Dict[str, Any]]:
    """Rolls back manifest services and state to the previous recorded manifest revision."""
    import json
    import uuid

    from .ha_coordinator import HACoordinator

    lease_name = f"manifest:{org_id}:{name}"
    holder = f"manifest-rb:{HACoordinator.get_node_id()}:{uuid.uuid4().hex[:8]}"
    lease = HACoordinator.try_acquire_or_renew_lease(lease_name, holder_id=holder, ttl_seconds=LEASE_TTL_S)
    if not lease.get("is_leader"):
        raise RuntimeError(f"Manifest '{name}' is currently locked by another operation")
    fencing_token = int(lease["fencing_token"])
    fence = _make_fence(lease_name, holder, fencing_token)
    stop_renewing = _keep_lease(lease_name, holder, fencing_token)

    try:
        existing_row = _load_deployment_row(org_id, name)
        if not existing_row:
            return None
        if existing_row.get("status") == TORN_DOWN:
            raise ValueError(f"Stack '{name}' was torn down; deploy it again (`fereld deploy`) instead of rolling back")
        rev_row = _latest_revision(org_id, name)
        if not rev_row:
            raise ValueError("No previous manifest revision available for rollback")

        current_services = json.loads(existing_row.get("services_json") or "{}")
        target_services = json.loads(rev_row.get("services_json") or "{}")
        restored_services, retained = _restore_services(org_id, name, current_services, target_services, fence)

        fence()
        _commit_state(
            org_id, name, existing_row["project_id"], existing_row["env_id"], rev_row["spec_hash"],
            json.loads(existing_row.get("policies_json") or "{}"), restored_services, json.loads(rev_row["order_json"]),
            "ROLLED_BACK", fencing_token, delete_revision_id=rev_row["revision_id"],
        )
        return {
            "name": name,
            "project_id": existing_row["project_id"],
            "env_id": existing_row["env_id"],
            "services": {k: v for k, v in restored_services.items() if not v.get("retained")},
            "retained_services": retained,
            "order": json.loads(rev_row["order_json"]),
            "spec_hash": rev_row["spec_hash"],
            "fencing_token": fencing_token,
            "status": "ROLLED_BACK",
        }
    finally:
        stop_renewing()
        HACoordinator.release_lease(lease_name, holder_id=holder)


def _component_volumes(org_id: str, stack: str, rec: Dict[str, Any]) -> List[str]:
    """Docker named volumes owned by one stack component."""
    if rec.get("kind") == "managed_service" and rec.get("service_id"):
        return [f"fereld-svc-{rec['service_id']}-data"]
    if rec.get("kind") in ("app", "worker"):
        return [stack_volume_name(org_id, stack, v["volume"]) for v in (rec.get("config") or {}).get("volumes") or []]
    return []


def _remove_volume(volume: str) -> Tuple[bool, Optional[str]]:
    """(gone, error). A volume that does not exist counts as gone."""
    proc = manifest_runtime._docker_cmd(["volume", "rm", volume], timeout=30.0)
    if proc is None:
        return False, "Docker runtime unavailable"
    if proc.returncode == 0 or "no such volume" in (proc.stderr or "").lower():
        return True, None
    return False, (proc.stderr or "").strip() or "docker volume rm failed"


def teardown_manifest(org_id: str, name: str, *, delete_data: bool = False, confirm: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Tears a deployed stack down under the stack's fenced reconciliation lease.

    Default: stateless apps/workers, inference processes and stateless managed services are removed; data-bearing
    services (databases, vector DBs, object storage, apps with volumes) keep running and every volume is kept. They
    stay recorded as retained, so a later deploy of the same stack re-adopts them with their data.
    ``delete_data`` (requires ``confirm == name``) also removes the data-bearing services and every stack volume.
    The stack network is removed once nothing is attached to it. The stack record is marked TORN_DOWN (revisions are
    kept). Re-running is idempotent. Returns None when the stack was never deployed.
    """
    import json
    import uuid

    from .ha_coordinator import HACoordinator
    from .hosting import HostingPlatform

    if delete_data and confirm != name:
        raise ValueError(f"delete_data removes databases and volumes permanently: pass confirm='{name}' (the stack name) to proceed")

    lease_name = f"manifest:{org_id}:{name}"
    holder = f"manifest-td:{HACoordinator.get_node_id()}:{uuid.uuid4().hex[:8]}"
    lease = HACoordinator.try_acquire_or_renew_lease(lease_name, holder_id=holder, ttl_seconds=LEASE_TTL_S)
    if not lease.get("is_leader"):
        raise RuntimeError(f"Manifest '{name}' is currently being reconciled by another worker")
    fencing_token = int(lease["fencing_token"])
    fence = _make_fence(lease_name, holder, fencing_token)
    stop_renewing = _keep_lease(lease_name, holder, fencing_token)
    try:
        row = _load_deployment_row(org_id, name)
        if not row:
            return None
        was_torn_down = row.get("status") == TORN_DOWN
        services: Dict[str, Any] = json.loads(row.get("services_json") or "{}")
        order = json.loads(row.get("order_json") or "[]")
        removed: List[str] = []
        deleted_data: List[str] = []
        kept: Dict[str, Any] = {}
        retained_volumes: List[str] = []
        deleted_volumes: List[str] = []
        errors: List[Dict[str, Any]] = []

        # Dependents first: apps go before the databases they use.
        for sname in reversed(_ordered_names(services, order)):
            rec = services[sname]
            volumes = _component_volumes(org_id, name, rec)
            data = bool(rec.get("retained")) or _is_data_bearing(org_id, rec)
            never_provisioned = not (rec.get("service_id") or rec.get("app_id") or rec.get("process_id"))
            fence()
            if never_provisioned:
                removed.append(sname)  # a pending/failed record with nothing behind it
                continue
            if data and not delete_data:
                kept[sname] = {**{k: v for k, v in rec.items() if k not in ("pending_removal", "desired", "apply_error")},
                               "retained": True, "apply_state": "retained"}
                retained_volumes.extend(volumes)
                continue
            try:
                _cleanup_removed_service(org_id, rec, force_data=data)
            except ManifestFenceLost:
                raise
            except Exception as exc:
                log.warning("Teardown of manifest component %s failed", sname, exc_info=True)
                errors.append({"service": sname, "error": str(exc)})
                kept[sname] = rec
                continue
            (deleted_data if data else removed).append(sname)
            for vol in volumes:
                if not delete_data:
                    retained_volumes.append(vol)
                    continue
                fence()
                gone, err = _remove_volume(vol)
                if gone:
                    deleted_volumes.append(vol)
                else:
                    errors.append({"volume": vol, "error": err})

        network = stack_network_name(org_id, name)
        fence()
        network_removed = HostingPlatform.remove_network_if_empty(network)
        fence()
        _commit_state(org_id, name, row["project_id"], row["env_id"], row.get("spec_hash") or "",
                      json.loads(row.get("policies_json") or "{}"), kept, order, TORN_DOWN, fencing_token)
        retained = sorted(k for k, v in kept.items() if v.get("retained"))
        out: Dict[str, Any] = {
            "name": name,
            "status": TORN_DOWN,
            "delete_data": bool(delete_data),
            "already_torn_down": was_torn_down and not removed and not deleted_data,
            "removed_services": sorted(removed),
            "deleted_data_services": sorted(deleted_data),
            "retained_services": retained,
            "retained_volumes": sorted(set(retained_volumes)),
            "deleted_volumes": sorted(deleted_volumes),
            "network": network,
            "network_removed": network_removed,
            "errors": errors,
            "fencing_token": fencing_token,
        }
        if retained:
            out["hint"] = (f"Data-bearing services {retained} and their volumes were kept; `fereld deploy` re-adopts them. "
                           f"To delete them permanently: `fereld teardown {name} --delete-data`.")
        if not network_removed:
            out["network_note"] = "network kept: containers are still attached to it" if retained or errors else "network could not be removed"
        return out
    finally:
        stop_renewing()
        HACoordinator.release_lease(lease_name, holder_id=holder)


def standalone_service_connection(org_id: str, service_id: str) -> Dict[str, Any]:
    """Connection details of a managed service by id. A manifest stack's service is answered like
    managed_service_connection; a standalone one gets `uri` with host = its name, an alias on the org network
    (`<name>.<org>.internal` is one too). A standalone container that predates the org network is attached to it
    (`docker network connect`, no restart). Contains the password: never log it."""
    from urllib.parse import urlsplit, urlunsplit

    from .hosting import HostingPlatform
    from .security import decrypt_secret_payload

    row = _query_one(
        "SELECT service_id, name, template_type, port, status, internal_host, connection_uri_enc FROM managed_services "
        "WHERE service_id = ? AND org_id = ?",
        (service_id, org_id),
    )
    if not row or row.get("status") == "REMOVED":
        raise LookupError(f"managed service '{service_id}' not found in this organization")
    owner = HostingPlatform.manifest_service_ids(org_id).get(service_id)
    if owner:
        res = managed_service_connection(org_id, owner[0], owner[1])
        return {**res, "scope": "stack", "name": row["name"]}

    stored = urlsplit(decrypt_secret_payload(row["connection_uri_enc"])["uri"])
    port = int(row.get("port") or stored.port or 0)
    creds = stored.netloc.rsplit("@", 1)[0]
    name = row["name"]
    container = f"fereld-svc-{service_id}"
    net = HostingPlatform.org_network(org_id, [name, row["internal_host"]])
    reachable, ctr = manifest_runtime._docker_inspect("container", container)
    networks = ((ctr or {}).get("NetworkSettings") or {}).get("Networks")
    if reachable and isinstance(networks, dict) and net["name"] not in networks:
        try:
            HostingPlatform.ensure_network(net["name"], net["labels"])
            HostingPlatform.connect_network(container, net["name"], net["aliases"])
        except RuntimeError:
            log.warning("Could not attach %s to the org network", container, exc_info=True)
    host_uri = None
    proc = manifest_runtime._docker_cmd(["port", container, f"{port}/tcp"])
    if proc is not None and proc.returncode == 0 and (proc.stdout or "").strip():
        host_port = (proc.stdout or "").strip().splitlines()[0].rsplit(":", 1)[-1]
        host_uri = urlunsplit((stored.scheme, f"{creds}@127.0.0.1:{host_port}", stored.path, stored.query, ""))
    return {
        "scope": "org",
        "service_id": service_id,
        "name": name,
        "template": row.get("template_type"),
        "status": row.get("status"),
        "network": net["name"],
        "host": name,
        "internal_host": row["internal_host"],
        "port": port,
        "username": stored.username,
        "database": stored.path.lstrip("/") or None,
        "uri": urlunsplit((stored.scheme, f"{creds}@{name}:{port}", stored.path, stored.query, "")),
        "internal_uri": urlunsplit((stored.scheme, f"{creds}@{row['internal_host']}:{port}", stored.path, stored.query, "")),
        "host_uri": host_uri,
    }
