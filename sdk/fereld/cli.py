import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from typing import Optional
import urllib.request
import urllib.error
import urllib.parse
from .config import config
from ._ws import connect_authenticated
from .hosting import add_host_parser, run_host
from .compose_import import add_import_parser, run_import

def api_request(path: str, method: str = "GET", data: dict = None, timeout: float = None):
    if not config.api_key:
        print(
            "\033[31m[Auth Error]\033[0m Missing Fereld API key. "
            "Run `fereld login` or set `FERELD_API_KEY` in your environment "
            "(or start the local control plane for loopback quickstart)."
        )
        sys.exit(1)
    url = f"{config.control_plane_url}{path}"
    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
        "User-Agent": "Fereld-CLI"
    }
    body = json.dumps(data).encode("utf-8") if data else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        # Deploys wait for builds and health checks server-side; FERELD_CLI_TIMEOUT overrides.
        if timeout is None:
            timeout = float(os.getenv("FERELD_CLI_TIMEOUT", "600" if method != "GET" else "30"))
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        if e.code == 401:
            print(
                f"\033[31m[Unauthorized 401]\033[0m Control Plane at {config.control_plane_url} rejected your API key. "
                "Run `fereld login` or verify `FERELD_API_KEY`."
            )
        else:
            print(f"\033[31m[Error {e.code}]\033[0m {detail}")
        sys.exit(1)
    except Exception as e:
        print(
            f"\033[31m[Connection Error]\033[0m Could not connect to {config.control_plane_url}: {e}\n"
            "Verify the control plane is running and FERELD_CONTROL_PLANE_URL is correct."
        )
        sys.exit(1)

def format_drift_report(report: dict) -> str:
    """Human-readable rendering of a manifest drift report (one line per component, diffs indented)."""
    colors = {"in_sync": "32", "drifted": "33", "unhealthy": "33", "missing": "31", "pending": "31", "failed": "31", "unknown": "90"}
    status = report.get("status", "UNKNOWN")
    status_color = "32" if status == "ACTIVE" else ("33" if status in ("DEGRADED", "UNKNOWN") else ("90" if status == "TORN_DOWN" else "31"))
    lines = [f"\033[1mStack {report.get('name')}\033[0m: \033[{status_color}m{status}\033[0m (recorded: {report.get('recorded_status')})"]
    if report.get("spec_changed"):
        lines.append("  ! local fereld.yaml differs from the last applied revision (run `fereld deploy` to apply it)")
    if not report.get("apply_complete", True):
        lines.append("  ! last apply did not complete; re-run `fereld deploy` to resume")
    for comp in list(report.get("components", [])) + list(report.get("retained_services", [])):
        state = comp.get("state", "unknown")
        tags = []
        if comp.get("retained"):
            tags.append("retained after teardown" if report.get("torn_down") else "retained, not in manifest")
        if comp.get("data_bearing"):
            tags.append("data-bearing")
        if not comp.get("required", True):
            tags.append("optional")
        tag = f" [{', '.join(tags)}]" if tags else ""
        lines.append(f"  \033[{colors.get(state, '0')}m{state:<10}\033[0m {comp.get('component')} ({comp.get('kind')}){tag}")
        for diff in comp.get("diffs", []):
            fix = "" if diff.get("repairable", True) and not comp.get("data_bearing") else " (manual)"
            lines.append(f"      - {diff.get('field')}: expected {diff.get('expected')!r}, actual {diff.get('actual')!r}{fix}")
        for warning in comp.get("warnings", []):
            lines.append(f"      ! {warning}")
        for note in comp.get("notes", []):
            lines.append(f"      · {note}")
    if report.get("manual_action_required"):
        lines.append(f"  Manual action required: {', '.join(report['manual_action_required'])}")
    if report.get("torn_down"):
        lines.append(f"  {report.get('hint') or 'Stack was torn down.'}")
    return "\n".join(lines)


def _stack_name(target: str) -> str:
    """A stack name, or the `name:` of a fereld.yaml path."""
    if str(target).endswith((".yaml", ".yml")) and os.path.isfile(target):
        with open(target, "r", encoding="utf-8") as fh:
            text = fh.read()
        try:
            import yaml

            doc = yaml.safe_load(text) or {}
            name = doc.get("name") if isinstance(doc, dict) else None
        except ImportError:  # pyyaml is optional in the SDK: the top-level `name:` line is enough
            import re

            match = re.search(r"^name:\s*['\"]?([^'\"#\s]+)", text, re.M)
            name = match.group(1) if match else None
        if not name:
            print(f"error: {target} has no top-level `name:`", file=sys.stderr)
            sys.exit(2)
        return str(name)
    return str(target)


def format_teardown_report(res: dict) -> str:
    lines = [f"\033[1mStack {res.get('name')}\033[0m: {res.get('status')}"
             + (" (already torn down; nothing left to remove)" if res.get("already_torn_down") else "")]
    if res.get("removed_services"):
        lines.append(f"  removed:            {', '.join(res['removed_services'])}")
    if res.get("deleted_data_services"):
        lines.append(f"  deleted with data:  {', '.join(res['deleted_data_services'])}")
    if res.get("deleted_volumes"):
        lines.append(f"  deleted volumes:    {', '.join(res['deleted_volumes'])}")
    if res.get("retained_services"):
        lines.append(f"  \033[33mretained (data):\033[0m    {', '.join(res['retained_services'])}")
    if res.get("retained_volumes"):
        lines.append(f"  \033[33mretained volumes:\033[0m   {', '.join(res['retained_volumes'])}")
    lines.append(f"  network {res.get('network')}: " + ("removed" if res.get("network_removed") else (res.get("network_note") or "kept")))
    for err in res.get("errors") or []:
        lines.append(f"  \033[31merror\033[0m {err.get('service') or err.get('volume')}: {err.get('error')}")
    if res.get("hint"):
        lines.append(f"  {res['hint']}")
    return "\n".join(lines)


def teardown_command(target: str, delete_data: bool = False, yes: bool = False, as_json: bool = False) -> int:
    name = _stack_name(target)
    if not yes:
        if not sys.stdin.isatty():
            print("error: refusing to tear down without confirmation; pass --yes", file=sys.stderr)
            return 2
        if delete_data:
            print(f"This PERMANENTLY deletes every service of stack '{name}', including databases, and all of its volumes.")
            if input(f"Type the stack name ({name}) to confirm: ").strip() != name:
                print("Aborted.")
                return 1
        else:
            print(f"Stateless services of stack '{name}' will be removed; databases, storage and volumes are kept.")
            if input("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Aborted.")
                return 1
    query = urllib.parse.urlencode({"delete_data": "true", "confirm": name}) if delete_data else ""
    res = api_request(f"/v1/hosting/manifests/{urllib.parse.quote(name, safe='')}" + (f"?{query}" if query else ""), method="DELETE")
    print(json.dumps(res, indent=2) if as_json else format_teardown_report(res))
    return 1 if res.get("errors") else 0


def manifest_rollback_command(target: str, yes: bool = False, as_json: bool = False) -> int:
    """Roll a fereld.yaml stack back to its previous successful revision (data is not rolled back)."""
    name = _stack_name(target)
    if not yes:
        if not sys.stdin.isatty():
            print("error: refusing to roll back without confirmation; pass --yes", file=sys.stderr)
            return 2
        print(f"Stack '{name}' returns to its previous revision. Database contents are NOT rolled back.")
        if input("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Aborted.")
            return 1
    res = api_request(f"/v1/hosting/manifests/{urllib.parse.quote(name, safe='')}/rollback?confirm=true", method="POST")
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Stack {name} rolled back: {res.get('status', 'done')}"
              + (f" (revision {res.get('revision')})" if res.get("revision") is not None else ""))
    return 0 if str(res.get("status", "")).upper() not in ("FAILED", "ERROR") else 1


def manifest_drift_command(target: str, as_json: bool = False) -> int:
    if str(target).endswith((".yaml", ".yml")) and os.path.isfile(target):
        with open(target, "r", encoding="utf-8") as fh:
            report = api_request("/v1/hosting/manifests/drift", method="POST", data={"yaml_content": fh.read()})
    else:
        report = api_request(f"/v1/hosting/manifests/{urllib.parse.quote(str(target), safe='')}/drift")
    print(json.dumps(report, indent=2) if as_json else format_drift_report(report))
    return 0 if report.get("status") == "ACTIVE" and not report.get("spec_changed") else 1


async def run_interactive_shell(image: str, gpu: str):
    ws_url = f"{config.ws_url}/ws/shell?" + urllib.parse.urlencode({"image": image, "gpu": gpu})
    print(f"\033[36m[Fereld]\033[0m Connecting interactive shell (image: \033[1m{image}\033[0m)...")

    try:
        async with connect_authenticated(ws_url, config.api_key) as ws:
            is_tty = sys.stdin.isatty()
            old_settings = None

            if is_tty and os.name == "posix":
                import termios
                import tty
                old_settings = termios.tcgetattr(sys.stdin)
                tty.setraw(sys.stdin.fileno())

            loop = asyncio.get_running_loop()

            # Interactive PTY Window Resizing (SIGWINCH protocol)
            if is_tty and hasattr(signal, "SIGWINCH"):
                import shutil
                def on_winch(*_):
                    try:
                        cols, rows = shutil.get_terminal_size()
                        asyncio.run_coroutine_threadsafe(
                            ws.send(json.dumps({"type": "resize", "rows": rows, "cols": cols})),
                            loop
                        )
                    except Exception:
                        pass
                signal.signal(signal.SIGWINCH, on_winch)
                try:
                    cols, rows = shutil.get_terminal_size()
                    await ws.send(json.dumps({"type": "resize", "rows": rows, "cols": cols}))
                except Exception:
                    pass

            async def read_stdin():
                try:
                    while True:
                        char = await loop.run_in_executor(None, sys.stdin.read, 1)
                        if not char:
                            break
                        await ws.send(char)
                except Exception:
                    pass

            async def read_server():
                try:
                    async for msg in ws:
                        sys.stdout.write(msg)
                        sys.stdout.flush()
                except Exception:
                    pass

            try:
                done, pending = await asyncio.wait(
                    [asyncio.create_task(read_stdin()), asyncio.create_task(read_server())],
                    return_when=asyncio.FIRST_COMPLETED
                )
                for t in pending:
                    t.cancel()
            finally:
                if is_tty and old_settings:
                    import termios
                    termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old_settings)
                print("\r\n\033[33m[Fereld Shell Closed]\033[0m\r\n")

    except Exception as e:
        print(f"\033[31m[Shell Error]\033[0m {e}")

def _load_user_script(abs_path: str, module_name: str):
    """Import a user script as `module_name` so its functions pickle by value.

    Workers cannot import the script's synthetic module name, so cloudpickle must
    serialize its functions by value (as it does for __main__). Registration happens
    before execution because some decorators (cron, web endpoints) pickle at import.
    """
    import importlib.util
    import cloudpickle

    spec = importlib.util.spec_from_file_location(module_name, abs_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    cloudpickle.register_pickle_by_value(module)

    script_dir = os.path.dirname(abs_path)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)

    spec.loader.exec_module(module)
    return module

def deploy_script(script_path: str):
    abs_path = os.path.abspath(script_path)
    if not os.path.exists(abs_path):
        print(f"\033[31m[Deploy Error]\033[0m File not found: {script_path}")
        sys.exit(1)

    print(f"\033[36m[Fereld Deploy]\033[0m Inspecting \033[1m{os.path.basename(abs_path)}\033[0m...")

    module_name = f"fereld_deploy_{os.path.splitext(os.path.basename(abs_path))[0]}"
    try:
        module = _load_user_script(abs_path, module_name)
    except Exception as e:
        print(f"\033[31m[Deploy Error]\033[0m Failed executing {script_path}: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

    from .app import App
    apps = [v for v in module.__dict__.values() if isinstance(v, App)]
    if not apps:
        print(f"\033[33mNo Fereld App instance found in {script_path}!\033[0m")
        return

    for app in apps:
        print(f"\n\033[1m\033[32mSuccessfully Deployed App:\033[0m \033[1m{app.name}\033[0m")

        if app.registered_endpoints:
            print(f"  \033[36mWeb Endpoints ({len(app.registered_endpoints)}):\033[0m")
            for ep_name, ep_body in app.registered_endpoints.items():
                url = f"{config.control_plane_url}/web/{app.name}/{ep_name}"
                method = ep_body.get("method", "POST")
                auth_tag = " [Protected: Bearer Auth]" if ep_body.get("auth") else " [Public]"
                print(f"    • {method} \033[4m{url}\033[0m{auth_tag} (Scale-to-zero live)")

        if app.registered_crons:
            print(f"  \033[35mScheduled Cron Jobs ({len(app.registered_crons)}):\033[0m")
            for cron_name, cron_body in app.registered_crons.items():
                stype = cron_body.get("schedule_type")
                expr = cron_body.get("schedule_expr")
                desc = f"every {expr}s" if stype == "PERIOD" else f"cron({expr})"
                print(f"    • {app.name}/{cron_name} -> \033[1m{desc}\033[0m")

        if app.registered_functions:
            print(f"  \033[33mServerless Functions ({len(app.registered_functions)}):\033[0m")
            for fn_name, fn_obj in app.registered_functions.items():
                meta = []
                if fn_obj.gpu:
                    meta.append(f"GPU: {fn_obj.gpu}")
                if fn_obj.cpu:
                    meta.append(f"CPU: {fn_obj.cpu}")
                if fn_obj.memory:
                    meta.append(f"RAM: {fn_obj.memory}")
                if fn_obj.retries:
                    meta.append(f"Retries: {fn_obj.retries}")
                meta_str = f" [{', '.join(meta)}]" if meta else ""
                print(f"    • {app.name}/{fn_name} (Image: {fn_obj.image if isinstance(fn_obj.image, str) else fn_obj.image.tag}){meta_str}")
        print()

def volume_ls(vol_name: str, path: str = ""):
    res = api_request(f"/v1/volumes/{vol_name}/ls?path={path}")
    files = res.get("files", [])
    print(f"\n\033[1mVolume: {vol_name}\033[0m (Path: /{path.lstrip('/')}) [{len(files)} items]")
    print(f"{'TYPE':<8} {'SIZE':<14} {'NAME'}")
    print("-" * 55)
    for f in files:
        ftype = "\033[34mDIR\033[0m" if f["is_dir"] else "FILE"
        size = "-" if f["is_dir"] else f"{f['size_bytes']:,} B"
        print(f"{ftype:<17} {size:<14} {f['name']}")
    print()

def volume_put(vol_name: str, local_path: str, remote_path: str = ""):
    abs_local = os.path.abspath(os.path.expanduser(local_path))
    if not os.path.exists(abs_local):
        print(f"\033[31m[Error]\033[0m Local file not found: {local_path}")
        sys.exit(1)

    dest = remote_path or os.path.basename(abs_local)
    url = f"{config.control_plane_url}/v1/volumes/{vol_name}/upload?path={dest}"

    with open(abs_local, "rb") as f:
        file_bytes = f.read()

    req = urllib.request.Request(
        url,
        data=file_bytes,
        headers={
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/octet-stream",
            "User-Agent": "Fereld-CLI"
        },
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=30):
        print(f"\033[32mSuccessfully uploaded\033[0m {local_path} ({len(file_bytes):,} B) -> \033[36m{vol_name}:{dest}\033[0m")

def volume_get(vol_name: str, remote_path: str, local_path: str):
    url = f"{config.control_plane_url}/v1/volumes/{vol_name}/download?path={remote_path}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {config.api_key}", "User-Agent": "Fereld-CLI"})
    with urllib.request.urlopen(req, timeout=30) as res:
        content = res.read()
    dest = os.path.abspath(os.path.expanduser(local_path))
    if os.path.isdir(dest):
        dest = os.path.join(dest, os.path.basename(remote_path))
    with open(dest, "wb") as f:
        f.write(content)
    print(f"\033[32mDownloaded\033[0m \033[36m{vol_name}:{remote_path}\033[0m -> {dest} ({len(content):,} B)")

def volume_rm(vol_name: str, remote_path: str):
    api_request(f"/v1/volumes/{vol_name}/file?path={remote_path}", method="DELETE")
    print(f"\033[33mDeleted\033[0m \033[36m{vol_name}:{remote_path}\033[0m")

def show_ps():
    res = api_request("/api/ps")
    tasks = res.get("active_tasks", [])
    print(f"\n\033[1mFereld Active Tasks & Containers ({len(tasks)})\033[0m")
    if not tasks:
        print("  (No active tasks running currently)")
        print()
        return

    print(f"{'TASK ID':<10} {'STATUS':<10} {'APP / FUNCTION':<35} {'WORKER':<16} {'UPTIME'}")
    print("-" * 80)
    for t in tasks:
        fn_str = f"{t['app_name']}/{t['function_name']}"
        uptime = f"{t['uptime_seconds']}s"
        status_col = f"\033[32m{t['status']}\033[0m" if t['status'] == "RUNNING" else f"\033[33m{t['status']}\033[0m"
        print(f"{t['task_id'][:8]:<10} {status_col:<19} {fn_str:<35} {t['worker_id'][:14]:<16} {uptime}")
    print()

async def stream_or_show_logs(task_id: str, follow: bool = False):
    res = api_request(f"/v1/tasks/{task_id}/logs")
    logs = res.get("logs", [])
    status = res.get("status", "")
    print(f"\n\033[1mLogs for Task {task_id[:8]}\033[0m [Status: {status}]")
    print("-" * 60)
    for line in logs:
        sys.stdout.write(line)
    sys.stdout.flush()

    if follow and status in ("QUEUED", "RUNNING"):
        print("\033[36mStreaming live logs (--follow)...\033[0m")
        ws_url = f"{config.ws_url}/v1/tasks/{task_id}/stream"
        try:
            async with connect_authenticated(ws_url, config.api_key) as ws:
                while True:
                    raw = await ws.recv()
                    data = json.loads(raw)
                    if data.get("type") == "log":
                        sys.stdout.write(data.get("data", ""))
                        sys.stdout.flush()
                    elif data.get("type") == "error":
                        print(f"\n\033[31mTask Error:\033[0m {data.get('error')}")
                        break
                    elif data.get("type") == "done":
                        break
        except Exception:
            pass
    elif res.get("error"):
        print(f"\n\033[31mTask Error:\033[0m {res['error']}")
    print()

def run_script(target: str, raw_args: list):
    import inspect

    fn_name = None
    if "::" in target:
        script_path, fn_name = target.split("::", 1)
    else:
        script_path = target

    abs_path = os.path.abspath(script_path)
    if not os.path.exists(abs_path):
        print(f"\033[31m[Run Error]\033[0m File not found: {script_path}")
        sys.exit(1)

    mod_name = f"fereld_run_{os.path.splitext(os.path.basename(abs_path))[0]}"
    try:
        mod = _load_user_script(abs_path, mod_name)
    except Exception as e:
        print(f"\033[31m[Run Error]\033[0m Failed executing {script_path}: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

    from .app import App
    from .function import RemoteFunction

    target_fn = None

    if fn_name:
        clean_fn = fn_name.replace("::", ".")
        if "." in clean_fn:
            cls_name, method_name = clean_fn.split(".", 1)
            target_cls = None
            if hasattr(mod, cls_name):
                target_cls = getattr(mod, cls_name)
            else:
                for v in mod.__dict__.values():
                    if hasattr(v, "__name__") and v.__name__ == cls_name:
                        target_cls = v
                        break
            if target_cls:
                from .cls import RemoteClassWrapper
                if isinstance(target_cls, RemoteClassWrapper):
                    instance = target_cls()
                    target_fn = getattr(instance, method_name)
                elif inspect.isclass(target_cls):
                    instance = target_cls()
                    target_fn = getattr(instance, method_name)

        if not target_fn:
            if hasattr(mod, fn_name):
                target_fn = getattr(mod, fn_name)
            else:
                for v in mod.__dict__.values():
                    if isinstance(v, App) and fn_name in v.registered_functions:
                        target_fn = v.registered_functions[fn_name]
                        break
    else:
        for v in mod.__dict__.values():
            if isinstance(v, App) and getattr(v, "_local_entrypoint_fn", None):
                target_fn = v._local_entrypoint_fn
                break
        if not target_fn:
            for v in mod.__dict__.values():
                if isinstance(v, RemoteFunction):
                    target_fn = v
                    break

    if not target_fn:
        print(f"\033[31m[Run Error]\033[0m No @app.local_entrypoint() or RemoteFunction found in {script_path}!")
        sys.exit(1)

    kwargs = {}
    i = 0
    while i < len(raw_args):
        arg = raw_args[i]
        if arg.startswith("--"):
            key = arg[2:].replace("-", "_")
            if "=" in key:
                k, v = key.split("=", 1)
                kwargs[k] = v
                i += 1
            elif i + 1 < len(raw_args) and not raw_args[i + 1].startswith("--"):
                kwargs[key] = raw_args[i + 1]
                i += 2
            else:
                kwargs[key] = True
                i += 1
        else:
            i += 1

    actual_fn = target_fn.fn if isinstance(target_fn, RemoteFunction) else target_fn
    sig = inspect.signature(actual_fn)
    cast_kwargs = {}
    for k, v in kwargs.items():
        if k in sig.parameters:
            param = sig.parameters[k]
            ann = param.annotation
            if ann is int:
                cast_kwargs[k] = int(v)
            elif ann is float:
                cast_kwargs[k] = float(v)
            elif ann is bool and isinstance(v, str):
                cast_kwargs[k] = v.lower() in ("true", "1", "yes")
            else:
                cast_kwargs[k] = v
        else:
            cast_kwargs[k] = v

    fn_display = getattr(actual_fn, '__name__', 'entrypoint')
    print(f"\033[36m[fereld run]\033[0m Invoking \033[1m{fn_display}\033[0m with {cast_kwargs}...")
    if isinstance(target_fn, RemoteFunction):
        res = target_fn.remote(**cast_kwargs)
    else:
        res = target_fn(**cast_kwargs)

    if res is not None:
        print(f"\nResult: {res}")

def app_list():
    res = api_request("/v1/apps")
    apps = res.get("apps", [])
    print(f"\n\033[1mFereld Deployed Apps ({len(apps)})\033[0m")
    if not apps:
        print("  (No apps deployed currently. Deploy one with: fereld deploy <file.py>)")
        print()
        return
    print(f"{'APP NAME':<25} {'WEB ENDPOINTS':<40} {'CRON JOBS'}")
    print("-" * 90)
    for a in apps:
        eps_str = ", ".join(a["endpoints"]) if a["endpoints"] else "(None)"
        crons_str = ", ".join(a["crons"]) if a["crons"] else "(None)"
        print(f"\033[1m{a['app_name']:<25}\033[0m {eps_str:<40} {crons_str}")
    print()

def app_stop(app_name: str):
    res = api_request(f"/v1/apps/{app_name}/stop", method="POST")
    print(f"\033[33mDeployed app '{app_name}' stopped and undeployed.\033[0m")
    if res.get("removed_endpoints"):
        print(f"  • Removed endpoints: {res['removed_endpoints']}")
    if res.get("removed_crons"):
        print(f"  • Cancelled crons:   {res['removed_crons']}")

def task_cancel(task_id: str):
    res = api_request(f"/v1/tasks/{task_id}/cancel", method="POST")
    status = res.get("status")
    if status == "canceled":
        print(f"\033[33mTask {task_id[:8]} canceled successfully.\033[0m")
    elif status == "already_finished":
        print(f"\033[36mℹ Task {task_id[:8]} was already finished ({res.get('current_status')}).\033[0m")
    else:
        print(f"Response: {res}")

def run_tunnel(port: int, image: str = "python:3.10-slim", gpu: str = "false"):
    from .app import App
    app = App("cli-tunnel")

    @app.function(image=image, gpu=gpu, ports=[port], timeout=3600)
    def _tunnel_server():
        import http.server
        import socketserver
        print(f"[Fereld Tunnel] Serving on port {port} inside container...", flush=True)
        Handler = http.server.SimpleHTTPRequestHandler
        with socketserver.TCPServer(("", port), Handler) as httpd:
            httpd.serve_forever()

    print(f"[Fereld Tunnel] Forwarding container port \033[36m{port}\033[0m to \033[32mhttp://localhost:{port}\033[0m...")
    _tunnel_server.remote()

def run_login(server: Optional[str] = None, token: Optional[str] = None):
    from pathlib import Path
    import json

    config_dir = Path.home() / ".fereld"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_file = config_dir / "config.json"

    if not server:
        default_srv = config.control_plane_url or "http://localhost:8080"
        server = input(f"Enter Fereld Control Plane URL [{default_srv}]: ").strip() or default_srv

    if not token:
        default_tok = config.api_key or ""
        prompt = f"Enter Fereld API Key [{default_tok}]: " if default_tok else "Enter Fereld API Key: "
        token = input(prompt).strip() or default_tok
    if not token:
        print("\033[31m[Auth Error]\033[0m API key cannot be empty.")
        sys.exit(1)

    data = {
        "control_plane_url": server.rstrip("/"),
        "api_key": token
    }
    config_file.write_text(json.dumps(data, indent=2))
    os.chmod(config_file, 0o600)
    print(f"\033[32mAuthenticated successfully!\033[0m Configuration saved to \033[1m{config_file}\033[0m")

def launch_jupyter(port: int = 8888, gpu: str = "apple", image: str = "python:3.10-slim"):
    import webbrowser
    from .app import App
    from .image import Image

    print(f"Launching Fereld Jupyter Lab (GPU: \033[33m{gpu}\033[0m, Port: \033[36m{port}\033[0m)...")
    img = Image.debian_slim().pip_install("jupyterlab")
    app = App("jupyter-service")

    token = "fereld"

    @app.function(image=img, gpu=gpu, ports=[port], timeout=86400)
    def _run_jupyter():
        import subprocess
        cmd = [
            "jupyter", "lab",
            "--ip=0.0.0.0",
            f"--port={port}",
            "--no-browser",
            "--allow-root",
            f"--ServerApp.token={token}",
            f"--NotebookApp.token={token}"
        ]
        print(f"[Jupyter Lab] Running on 0.0.0.0:{port} inside container...", flush=True)
        subprocess.run(cmd)

    url = f"http://localhost:{port}/lab?token={token}"
    print("=" * 72)
    print("Fereld GPU Jupyter Lab Server Active!")
    print("=" * 72)
    print(f"  • Forwarded URL: \033[32m{url}\033[0m")
    print(f"  • Security Token:\033[33m{token}\033[0m")
    print(f"  • Hardware GPU:  {gpu}")
    print("=" * 72)
    print("Press Ctrl+C to shutdown.")

    try:
        webbrowser.open(url)
    except Exception:
        pass

    _run_jupyter.remote()

def run_tests(pattern: str = "*", stop_on_fail: bool = False):
    test_runner = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "tests", "run_all_examples.py"))
    cmd = [sys.executable, test_runner, pattern]
    if stop_on_fail:
        cmd.append("--stop-on-fail")
    res = subprocess.run(cmd)
    sys.exit(res.returncode)

def show_usage(app_name: Optional[str] = None):
    res = api_request("/v1/telemetry/usage")
    if not res:
        print("Could not fetch compute telemetry.")
        return

    print("\n" + "=" * 65)
    print("\033[1mFereld compute usage\033[0m")
    print("=" * 65)
    print(f"  • Total Tasks Executed:   \033[1m{res.get('total_tasks', 0)}\033[0m")
    print(f"  • Total CPU Core-Seconds: \033[36m{res.get('total_cpu_seconds', 0.0):.2f}s\033[0m")
    print(f"  • Total GPU Runtime:      \033[33m{res.get('total_gpu_seconds', 0.0):.2f}s\033[0m")
    print(f"  • Total Duration:         {res.get('total_duration_seconds', 0.0):.2f}s")
    print(f"  • Self-Hosted Compute:    \033[32m${res.get('total_estimated_cost_usd', 0.0):.4f}\033[0m")
    print("-" * 65)

    apps = res.get("apps", [])
    if apps:
        print(f"{'APP NAME':<25} {'TASKS':<8} {'DURATION':<12} {'COST ($)'}")
        print("-" * 65)
        for a in apps:
            if app_name and app_name != a["app_name"]:
                continue
            print(f"{a['app_name']:<25} {a['task_count']:<8} {a['duration']:>8.2f}s     ${a['cost']:>8.4f}")
    print("=" * 65 + "\n")

def org_list():
    res = api_request("/v1/orgs")
    orgs = res.get("organizations", []) if res else []
    print(f"\n\033[1mFereld Organizations ({len(orgs)})\033[0m")
    for o in orgs:
        print(f"  • \033[36m{o['name']}\033[0m (ID: {o['org_id']})")
    print()

def org_create(name: str):
    res = api_request("/v1/orgs", method="POST", data={"name": name})
    if res and res.get("org_id"):
        print(f"\033[32mOrganization created successfully!\033[0m ID: \033[1m{res['org_id']}\033[0m, Name: {res['name']}")

def token_list():
    res = api_request("/v1/keys")
    keys = res.get("keys", []) if res else []
    print(f"\n\033[1mFereld API Keys ({len(keys)})\033[0m")
    for k in keys:
        role_color = "\033[32m" if k['role'] == 'admin' else ("\033[33m" if k['role'] == 'member' else "\033[34m")
        print(f"  • \033[1m{k['name']:<18}\033[0m [{role_color}{k['role']}\033[0m] Org: {k['org_id']:<14} Token: {k['token_masked']} (ID: {k['key_id']})")
    print()

def token_create(name: str, role: str = "member", org_id: str = "default-org"):
    res = api_request("/v1/keys", method="POST", data={"name": name, "role": role, "org_id": org_id})
    if res and res.get("token"):
        print("\033[32mAPI Key created successfully!\033[0m")
        print(f"  • Name:  {res['name']}")
        print(f"  • Role:  \033[33m{res['role']}\033[0m")
        print(f"  • Org:   {res['org_id']}")
        print(f"  • Token: \033[32m{res['token']}\033[0m (Save this token now; it will not be shown again in full)")

def token_revoke(key_id: str):
    res = api_request(f"/v1/keys/{key_id}", method="DELETE")
    if res and res.get("status") == "revoked":
        print(f"\033[33mAPI Key '{key_id}' revoked.\033[0m")

def show_metrics():
    url = f"{config.control_plane_url}/metrics"
    req = urllib.request.Request(url, headers={"User-Agent": "Fereld-CLI"})
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            content = res.read().decode("utf-8")
            print("\n\033[1mFereld Prometheus & OpenTelemetry Metrics\033[0m")
            print("=" * 65)
            for line in content.splitlines():
                if line.startswith("#"):
                    print(f"\033[90m{line}\033[0m")
                elif line.strip():
                    parts = line.split(" ", 1)
                    if len(parts) == 2:
                        k, v = parts
                        print(f"  \033[36m{k}\033[0m \033[33m{v}\033[0m")
                    else:
                        print(f"  {line}")
            print("=" * 65)
    except Exception as e:
        print(f"Error fetching /metrics: {e}")

def workflow_list():
    res = api_request("/v1/workflows")
    wfs = res.get("workflows", [])
    print(f"\n\033[1mFereld DAG Workflows ({len(wfs)})\033[0m")
    print(f"{'WORKFLOW ID':<15} {'NAME':<25} {'STATUS':<15} {'STEPS'}")
    print("-" * 65)
    for wf in wfs:
        st_color = "\033[32m" if wf["status"] == "COMPLETED" else "\033[33m"
        st_str = f"{st_color}{wf['status']}\033[0m"
        step_names = ", ".join(s["step_name"] for s in wf.get("steps", []))
        print(f"{wf['workflow_id'][:12]:<15} {wf['name']:<25} {st_str:<24} {step_names}")
    print()

def workflow_show(workflow_id: str):
    wf = api_request(f"/v1/workflows/{workflow_id}")
    if not wf:
        print(f"Workflow '{workflow_id}' not found.")
        return
    print(f"\n\033[1mWorkflow: {wf['name']}\033[0m [{wf['workflow_id']}]")
    print(f"  • App:      {wf.get('app_name')}")
    print(f"  • Status:   {wf.get('status')}")
    print(f"  • Steps ({len(wf.get('steps', []))}):")
    for s in wf.get("steps", []):
        dur = f"{s.get('duration_seconds', 0.0):.2f}s"
        print(f"    \033[1m{s['step_name']}\033[0m [{s['status']}] ({dur})")
    print()

def autoscale_status():
    res = api_request("/v1/autoscaler/status")
    if not res:
        print("Could not connect to autoscaler.")
        return
    print("\n\033[1mFereld Cloud-Bursting Autoscaler\033[0m")
    print("=" * 60)
    print(f"  • Enabled:            {'Yes' if res.get('enabled') else 'No'}")
    print(f"  • Queue Depth:        {res.get('queue_depth', 0)} task(s)")
    print(f"  • Available Capacity: {res.get('total_available_capacity', 0)} slots")
    print(f"  • Last observed in-service instances: {res.get('in_service_instances_at_last_check')}")
    print(f"  • Instance limit: {res['max_cloud_workers']} · Scale-in requires operator draining")
    events = res.get("recent_events", [])
    if events:
        print(f"  • Recent Scaling Events ({len(events)}):")
        for ev in events[-5:]:
            print(f"    - {ev['type']} {ev.get('reason', '')}")
    print("=" * 60)

def autoscale_check():
    res = api_request("/v1/autoscaler/check", method="POST")
    print("\n\033[1mCloud-Burst Autoscaler Evaluation Triggered\033[0m")
    print(f"  • Decision: {res['status']}")
    print()

def artifact_list():
    res = api_request("/v1/artifacts")
    arts = res.get("artifacts", [])
    print(f"\n\033[1mFereld Model Artifact Registry ({len(arts)})\033[0m")
    print(f"{'ARTIFACT NAME':<25} {'VERSION':<10} {'SIZE':<12} {'CREATED'}")
    print("-" * 65)
    for a in arts:
        sz_mb = a.get("total_bytes", 0) / (1024 * 1024)
        c_time = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(a.get("created_at", time.time())))
        print(f"{a['name']:<25} {a['version']:<10} {sz_mb:>8.2f} MB   {c_time}")
    print()

def artifact_show(name: str, version: str = "latest"):
    art = api_request(f"/v1/artifacts/{name}/{version}")
    if not art:
        print(f"Artifact '{name}' not found.")
        return
    print(f"\n\033[1mArtifact: {art['name']}\033[0m (version: {art['version']})")
    sz_mb = art.get("total_bytes", 0) / (1024 * 1024)
    print(f"  • Total Size: {sz_mb:.2f} MB")
    print(f"  • Files ({len(art.get('manifest', {}))}):")
    for fname, meta in art.get("manifest", {}).items():
        f_kb = meta.get("size_bytes", 0) / 1024
        sha = meta.get("sha256", "")[:12]
        print(f"    - \033[36m{fname:<30}\033[0m {f_kb:>8.1f} KB  [sha256: {sha}...]")
    print()

def artifact_upload(name: str, local_path: str, version: str = "v1"):
    from .artifact import Artifact
    art = Artifact(name=name, version=version)
    if os.path.isdir(local_path):
        art.upload_dir(local_path)
    else:
        art.upload_file(local_path)
    print(f"\033[32mArtifact '{name}' (version {version}) uploaded & indexed successfully!\033[0m")

def cluster_ha_status():
    res = api_request("/v1/cluster/ha/status")
    if not res:
        print("Could not connect to cluster HA manager.")
        return
    print("\n\033[1mFereld Distributed Control Plane High Availability (HA)\033[0m")
    print("=" * 65)
    print(f"  • Storage Engine Backend: \033[36m{res.get('backend', 'sqlite').upper()}\033[0m")
    print(f"  • Local Node ID:          \033[1m{res.get('current_node_id')}\033[0m ({'Leader' if res.get('is_leader') else 'Follower'})")
    print(f"  • Active Cluster Nodes:   {res.get('active_nodes_count', 0)}")
    leader = res.get("leader")
    if leader:
        print(f"  • Elected Leader:         \033[32m{leader.get('node_id')}\033[0m ({leader.get('host')}:{leader.get('port')})")
    print("-" * 65)
    print(f"{'NODE ID':<25} {'ADDRESS':<18} {'ROLE':<10} {'STATUS'}")
    for n in res.get("nodes", []):
        st = "\033[32mACTIVE\033[0m" if n.get("is_active") else "\033[90mINACTIVE\033[0m"
        role_color = "\033[32m" if n.get("role") == "LEADER" else "\033[34m"
        print(f"{n['node_id']:<25} {n['host']}:{n['port']:<12} {role_color}{n.get('role', 'FOLLOWER'):<10}\033[0m {st}")
    print("=" * 65 + "\n")

def billing_status(org_id: str = "default-org"):
    res = api_request(f"/v1/billing/wallet?org_id={org_id}")
    if not res:
        print("Could not connect to billing service.")
        return
    wallet = res.get("wallet", {})
    print("\n\033[1mFereld Multi-Tenant Cloud Billing\033[0m")
    print("=" * 65)
    print(f"  • Organization:   \033[36m{wallet.get('org_id')}\033[0m")
    bal = wallet.get('balance_usd', 0.0)
    bal_color = "\033[32m" if bal > 0 else "\033[31m"
    print(f"  • Wallet Balance: {bal_color}${bal:.2f} USD\033[0m")
    print(f"  • Total Spent:    ${wallet.get('total_spent_usd', 0.0):.4f} USD")
    print("-" * 65)
    txs = res.get("recent_transactions", [])
    if txs:
        print(f"Recent Transactions ({len(txs)}):")
        for tx in txs[:5]:
            sign = "+" if tx.get("type") == "TOPUP" else "-"
            print(f"  • [{tx.get('type')}] {sign}${tx.get('amount_usd', 0.0):.4f} | {tx.get('description', '')}")
    print("=" * 65 + "\n")

def billing_topup(amount: float, org_id: str = "default-org"):
    res = api_request("/v1/billing/topup", method="POST", data={"amount_usd": amount, "org_id": org_id})
    if res and res.get("status") == "TOPPED_UP":
        print(f"\033[32mWallet topped up successfully!\033[0m Added: +${amount:.2f} USD | New Balance: \033[1;32m${res['new_balance_usd']:.2f} USD\033[0m")

def llm_list():
    res = api_request("/v1/models")
    models = res.get("data", []) if res else []
    print(f"\n\033[1mFereld OpenAI-Compatible Models ({len(models)})\033[0m")
    print(f"{'MODEL ID':<45} {'OBJECT':<10} {'OWNED BY'}")
    print("-" * 70)
    for m in models:
        print(f"\033[36m{m['id']:<45}\033[0m {m.get('object', 'model'):<10} {m.get('owned_by', 'fereld')}")
    print("=" * 70)
    print("Point OpenAI SDK to: \033[32mbase_url='http://localhost:8080/v1'\033[0m\n")

def sandbox_list(app_name: Optional[str] = None):
    url = f"/v1/sandboxes?app_name={app_name}" if app_name else "/v1/sandboxes"
    res = api_request(url)
    sandboxes = res.get("sandboxes", []) if res else []
    print(f"\n\033[1mFereld Active Sandboxes ({len(sandboxes)})\033[0m")
    print(f"{'SANDBOX ID':<20} {'APP':<20} {'IMAGE':<25} {'STATUS':<12} {'WORKER'}")
    print("-" * 85)
    for s in sandboxes:
        st_color = "\033[32m" if s.get("status") == "RUNNING" else "\033[31m"
        print(f"\033[36m{s['sandbox_id']:<20}\033[0m {s.get('app_name', '-'):<20} {s.get('image', '-'):<25} {st_color}{s.get('status', 'RUNNING'):<12}\033[0m {s.get('worker_id', '-')[:8]}")
    print("=" * 85 + "\n")

def lora_list():
    res = api_request("/v1/lora")
    loras = res.get("adapters", []) if res else []
    print(f"\n\033[1mFereld Dynamic LoRA Adapters ({len(loras)})\033[0m")
    print(f"{'ADAPTER ID':<25} {'BASE MODEL':<35} {'APP'}")
    print("-" * 75)
    for lora in loras:
        print(f"\033[36m{lora['adapter_id']:<25}\033[0m {lora.get('base_model', '-'):<35} {lora.get('app_name', '-')}")
    print("=" * 75 + "\n")

def domain_list():
    res = api_request("/v1/domains")
    domains = res.get("domains", []) if res else []
    print(f"\n\033[1mFereld Custom Vanity Domains ({len(domains)})\033[0m")
    print(f"{'DOMAIN':<30} {'TARGET ENDPOINT':<30} {'SSL / TLS STATUS'}")
    print("-" * 75)
    for d in domains:
        print(f"\033[36m{d['domain']:<30}\033[0m {d.get('app_name')}/{d.get('endpoint_name'):<20} \033[32m{d.get('ssl_status', 'ACTIVE')}\033[0m")
    print("=" * 75 + "\n")

def domain_add(domain: str, app_name: str, endpoint_name: str):
    res = api_request("/v1/domains", method="POST", data={"domain": domain, "app_name": app_name, "endpoint_name": endpoint_name})
    if res and res.get("status") == "CONNECTED":
        print(f"\033[32mDomain {domain} connected successfully!\033[0m Routing to \033[1m{app_name}/{endpoint_name}\033[0m with automatic TLS.")

def domain_remove(domain: str):
    res = api_request(f"/v1/domains/{domain}", method="DELETE")
    if res and res.get("status") == "DELETED":
        print(f"\033[32mDomain {domain} removed.\033[0m")

def run_debug(target: str, unknown_args: list):
    os.environ["FERELD_DEBUG"] = "1"
    print(f"\033[36m[Fereld Post-Mortem Debugger]\033[0m Enabled. Running \033[1m{target}\033[0m...")
    run_script(target, unknown_args)

def main():
    parser = argparse.ArgumentParser(prog="fereld", description="Fereld command-line client")
    subparsers = parser.add_subparsers(dest="command")

    # fereld run <script.py> [--args...]
    run_parser = subparsers.add_parser("run", help="Run a function or local entrypoint with CLI arguments")
    run_parser.add_argument("target", help="Script to run (e.g. app.py or app.py::my_func)")

    # fereld deploy
    deploy_parser = subparsers.add_parser("deploy", help="Deploy a Fereld app script or fereld.yaml manifest")
    deploy_parser.add_argument("script", help="Path to Python script or fereld.yaml manifest")
    deploy_parser.add_argument("--dry-run", action="store_true", help="Plan manifest deployment without applying")
    deploy_parser.add_argument("--repair", action="store_true", help="Manifest: redeploy drifted stateless components (data-bearing ones are only reported)")
    deploy_parser.add_argument("--rollback-on-failure", action="store_true", help="Manifest: on a partial failure, compensate and return to the last healthy revision")

    drift_parser = subparsers.add_parser("drift", help="Compare a deployed fereld.yaml stack against what is actually running")
    drift_parser.add_argument("target", help="Path to fereld.yaml or a deployed stack name")
    drift_parser.add_argument("--json", action="store_true", help="Print the raw drift report as JSON")

    rollback_parser = subparsers.add_parser("rollback", help="Roll a fereld.yaml stack back to its previous revision (data is not rolled back)")
    rollback_parser.add_argument("target", help="Stack name or fereld.yaml path")
    rollback_parser.add_argument("--yes", action="store_true", help="Skip the confirmation prompt")
    rollback_parser.add_argument("--json", action="store_true")

    teardown_parser = subparsers.add_parser("teardown", help="Tear down a deployed fereld.yaml stack (keeps databases and volumes)")
    teardown_parser.add_argument("target", help="Deployed stack name or path to its fereld.yaml")
    teardown_parser.add_argument("--delete-data", action="store_true",
                                 help="Also delete data-bearing services (databases, vector DBs, storage, apps with volumes) and all volumes")
    teardown_parser.add_argument("--yes", action="store_true", help="Do not prompt for confirmation")
    teardown_parser.add_argument("--json", action="store_true", help="Print the raw teardown report as JSON")

    # fereld app
    app_parser = subparsers.add_parser("app", help="Manage deployed Fereld apps")
    app_sub = app_parser.add_subparsers(dest="app_cmd")
    app_sub.add_parser("list", help="List all deployed apps, webhooks, and cron jobs")
    app_stop_p = app_sub.add_parser("stop", help="Stop and undeploy an app")
    app_stop_p.add_argument("name", help="Name of app to undeploy")

    # fereld cancel <task_id>
    cancel_parser = subparsers.add_parser("cancel", help="Cancel a running or queued task")
    cancel_parser.add_argument("task_id", help="Task ID to cancel")

    # fereld ps
    subparsers.add_parser("ps", help="List active running tasks and containers across cluster")

    # fereld logs <task_id>
    logs_parser = subparsers.add_parser("logs", help="Display or stream execution logs for a task")
    logs_parser.add_argument("task_id", help="Task ID to inspect")
    logs_parser.add_argument("--follow", "-f", action="store_true", help="Stream logs live over WebSocket")

    # fereld volume
    vol_parser = subparsers.add_parser("volume", help="Manage persistent shared volumes")
    vol_sub = vol_parser.add_subparsers(dest="volume_cmd")

    vol_ls = vol_sub.add_parser("ls", help="List files in a volume")
    vol_ls.add_argument("name", help="Volume name")
    vol_ls.add_argument("--path", default="", help="Subpath inside volume")

    vol_put = vol_sub.add_parser("put", help="Upload a file into a volume")
    vol_put.add_argument("name", help="Volume name")
    vol_put.add_argument("local_path", help="Local file path")
    vol_put.add_argument("remote_path", nargs="?", default="", help="Destination path in volume")

    vol_get = vol_sub.add_parser("get", help="Download a file from a volume")
    vol_get.add_argument("name", help="Volume name")
    vol_get.add_argument("remote_path", help="Path in volume")
    vol_get.add_argument("local_path", help="Local destination path")

    vol_rm = vol_sub.add_parser("rm", help="Delete a file or directory from a volume")
    vol_rm.add_argument("name", help="Volume name")
    vol_rm.add_argument("remote_path", help="Path in volume to delete")

    subparsers.add_parser("setup", help="Start a private local control plane and Docker worker")
    subparsers.add_parser("stop", help="Stop this user's local Fereld services without deleting data")
    worker_parser = subparsers.add_parser("worker", help="Enroll and manage trusted Docker workers")
    worker_sub = worker_parser.add_subparsers(dest="worker_cmd", required=True)
    worker_sub.add_parser("invite", help="Mint one single-use worker invitation valid for five minutes")
    withdraw = worker_sub.add_parser("withdraw", help="Invalidate an invitation before enrollment")
    withdraw.add_argument("invitation_id")
    verify = worker_sub.add_parser("verify", help="Run a small Docker workload in the selected region")
    verify.add_argument("--region", default="local")
    revoke = worker_sub.add_parser("revoke", help="Disconnect and revoke an enrolled worker")
    revoke.add_argument("worker_id")
    w_join = worker_sub.add_parser("join", help="Enroll or reconnect a worker in the foreground")
    transport = w_join.add_mutually_exclusive_group(required=True)
    transport.add_argument("--ssh", help="Trusted SSH destination running fereld setup on port 8080")
    transport.add_argument("--server", help="HTTPS control plane origin or loopback URL")
    w_join.add_argument("--token", metavar="FILE", help="Read the invitation from a private file instead of prompting")
    w_join.add_argument("--max-containers", type=int, default=4, help="Max concurrent container executions")
    w_join.add_argument("--region", default="local", help="Worker geographic region tag (e.g. 'local', 'us-east', 'eu-west')")

    # fereld shell
    shell_parser = subparsers.add_parser("shell", help="Launch an interactive terminal shell inside a remote container")
    shell_parser.add_argument("--image", default="python:3.10-slim", help="Container base image")
    shell_parser.add_argument("--gpu", default="false", help="Request GPU hardware (e.g. apple, 4090, a100, true)")

    # fereld tunnel
    tunnel_parser = subparsers.add_parser("tunnel", help="Forward a remote container port to localhost")
    tunnel_parser.add_argument("port", type=int, help="Port to expose/forward (e.g. 8000)")
    tunnel_parser.add_argument("--image", default="python:3.10-slim", help="Container base image")
    tunnel_parser.add_argument("--gpu", default="false", help="Request GPU hardware")

    # fereld secret
    secret_parser = subparsers.add_parser("secret", help="Manage encrypted environment secrets")
    secret_sub = secret_parser.add_subparsers(dest="secret_cmd")

    set_parser = secret_sub.add_parser("set", help="Create or update a secret")
    set_parser.add_argument("name", help="Secret name (e.g. huggingface-key)")
    set_parser.add_argument("pairs", nargs="+", help="KEY=VALUE pairs (e.g. HF_TOKEN=hf_xxx)")

    secret_sub.add_parser("list", help="List all named secrets")

    del_parser = secret_sub.add_parser("delete", help="Delete a secret")
    del_parser.add_argument("name", help="Secret name to delete")

    # fereld service
    service_parser = subparsers.add_parser("service", help="Managed services (of a fereld.yaml stack, or standalone)")
    service_sub = service_parser.add_subparsers(dest="service_cmd")
    uri_parser = service_sub.add_parser("uri", help="Print a managed service's connection URI (contains its password)")
    uri_parser.add_argument("stack", nargs="?", help="Manifest (stack) name")
    uri_parser.add_argument("service", nargs="?", help="Service name in fereld.yaml, e.g. db")
    uri_parser.add_argument("--id", dest="service_id", help="Service id (svc_...) of a standalone service from `POST /v1/hosting/services`")
    uri_parser.add_argument("--host", action="store_true",
                            help="Print the URI published on the control-plane host instead of the in-network one")
    uri_parser.add_argument("--json", action="store_true", help="Print every connection field as JSON")

    # fereld status
    status_parser = subparsers.add_parser("status", help="Show cluster status, workers, and tasks")
    status_parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    init_parser = subparsers.add_parser("init", help="Generate a starter fereld.yaml universal manifest")
    init_parser.add_argument("--template", default="", help="Stack template name (e.g. private-rag, nextjs-ai-saas)")
    init_parser.add_argument("--list", action="store_true", help="List available complete AI stack templates")
    doctor_parser = subparsers.add_parser("doctor", help="Check local environment, Docker, GPU, and control plane")
    doctor_parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    doctor_parser.add_argument("--host-project", help="Check recovery readiness of a Git-backed Compose project")
    doctor_parser.add_argument("--database", help="PostgreSQL service for the Compose recovery check")

    scan_parser = subparsers.add_parser("scan", help="Scan an existing Docker Compose project for recovery readiness")
    scan_parser.add_argument("target", nargs="?", default=".", help="Compose file or project directory")
    scan_parser.add_argument("--json", action="store_true", help="Output scan results as JSON")

    rep_parser = subparsers.add_parser("report", help="Generate a recovery readiness & evidence report")
    rep_parser.add_argument("target", nargs="?", default=".", help="Compose file or project directory")
    rep_parser.add_argument("--json", action="store_true", help="Output report as JSON")
    rep_parser.add_argument("--out", default="", help="Optional output file path")

    vai_parser = subparsers.add_parser("verify-ai", help="Run AI quality, permission, citation, and regression checks")
    vai_parser.add_argument("suite", help="Path to AI verification suite YAML/JSON file")
    approval = vai_parser.add_mutually_exclusive_group()
    approval.add_argument("--baseline", help="Require a previously reviewed contract")
    approval.add_argument("--approve-baseline", help="Create a new approval after all checks pass")
    vai_parser.add_argument("--metrics-out", help="Write Prometheus textfile metrics")
    vai_parser.add_argument("--repeat", type=int, help="Repeat every case in order and block drift")
    vai_parser.add_argument("--release", help="Public release identifier")
    vai_parser.add_argument("--json", action="store_true", help="Output report as JSON")
    vai_parser.add_argument("--html", action="store_true", help="Output customer-ready HTML report")
    vai_parser.add_argument("--out", default="", help="Optional output file path")
    vai_parser.add_argument("--history-dir", default="", help="Directory for historical verification runs")
    vai_parser.add_argument("--webhook", default="", help="Webhook URL to alert when verification fails")
    vai_parser.add_argument("--no-history", action="store_true", help="Do not persist run history")
    vai_parser.add_argument(
        "--accept-removed",
        action="store_true",
        help="Approve the current case list as the new baseline after deliberately removing cases",
    )

    agency_parser = subparsers.add_parser("agency-summary", help="Summarize latest AI verification runs across all client suites")
    agency_parser.add_argument("--history-dir", default="", help="Root directory for AI verification history")
    agency_parser.add_argument("--json", action="store_true", help="Output summary as JSON")
    plan_parser = subparsers.add_parser("plan", help="Dry-run plan a fereld.yaml manifest")
    plan_parser.add_argument("manifest", help="Path to fereld.yaml")

    # fereld test [pattern]
    test_parser = subparsers.add_parser("test", help="Run Fereld regression test suite across examples")
    test_parser.add_argument("pattern", nargs="?", default="*", help="Pattern filter for examples (e.g. 01*, *gpu*)")
    test_parser.add_argument("--stop-on-fail", action="store_true", help="Stop execution immediately on first failure")

    # fereld login [--server URL] [--token KEY]
    login_parser = subparsers.add_parser("login", help="Authenticate with Fereld Control Plane and save credentials")
    login_parser.add_argument("--server", default=None, help="Fereld control plane URL (default: http://localhost:8080)")
    login_parser.add_argument("--token", default=None, help="API Key / Token for Fereld")

    # fereld token set <token>
    token_parser = subparsers.add_parser("token", help="Manage authentication token and RBAC API keys")
    token_sub = token_parser.add_subparsers(dest="token_cmd")
    token_set = token_sub.add_parser("set", help="Set active authentication token in local config")
    token_set.add_argument("token", help="Fereld API Key / Token")
    token_set.add_argument("--server", default=None, help="Fereld control plane URL")

    token_sub.add_parser("list", help="List all active API keys and RBAC roles")
    token_create_parser = token_sub.add_parser("create", help="Create a new scoped API key")
    token_create_parser.add_argument("name", help="Name/description for key")
    token_create_parser.add_argument("--role", default="member", choices=["admin", "member", "read_only"], help="Role permission")
    token_create_parser.add_argument("--org", default="default-org", help="Organization ID")
    token_revoke_parser = token_sub.add_parser("revoke", help="Revoke an API key")
    token_revoke_parser.add_argument("key_id", help="API Key ID to revoke")

    # fereld org
    org_parser = subparsers.add_parser("org", help="Manage multi-tenant organizations")
    org_sub = org_parser.add_subparsers(dest="org_cmd")
    org_sub.add_parser("list", help="List all organizations")
    org_create_p = org_sub.add_parser("create", help="Create a new organization")
    org_create_p.add_argument("name", help="Organization name")

    # fereld usage
    usage_parser = subparsers.add_parser("usage", help="Show compute usage per app")
    usage_parser.add_argument("--app", default=None, help="Filter usage by application name")

    # fereld launch jupyter [--port 8888] [--gpu apple] [--image python:3.10-slim]
    launch_parser = subparsers.add_parser("launch", help="Launch interactive developer services (e.g. jupyter)")
    launch_sub = launch_parser.add_subparsers(dest="launch_target")
    jupyter_parser = launch_sub.add_parser("jupyter", help="Launch one-click GPU Jupyter Lab notebook")
    jupyter_parser.add_argument("--port", type=int, default=8888, help="Port to forward jupyter notebook to")
    jupyter_parser.add_argument("--gpu", default="apple", help="GPU hardware device (apple, 4090, a100, true, false)")
    jupyter_parser.add_argument("--image", default="python:3.10-slim", help="Container base image")

    # fereld workflow
    wf_parser = subparsers.add_parser("workflow", help="Inspect DAG workflows and pipeline runs")
    wf_sub = wf_parser.add_subparsers(dest="wf_cmd")
    wf_sub.add_parser("list", help="List all workflow pipeline executions")
    wf_show = wf_sub.add_parser("show", help="Inspect a specific workflow execution")
    wf_show.add_argument("workflow_id", help="Workflow ID to inspect")

    # fereld metrics
    subparsers.add_parser("metrics", help="Display live Prometheus and OpenTelemetry cluster metrics")

    # fereld autoscale
    as_parser = subparsers.add_parser("autoscale", help="Manage cloud-bursting autoscaler")
    as_sub = as_parser.add_subparsers(dest="autoscale_cmd")
    as_sub.add_parser("status", help="Show autoscaler status and cloud workers")
    as_sub.add_parser("trigger", help="Trigger an immediate scaling evaluation")

    # fereld artifact
    art_parser = subparsers.add_parser("artifact", help="Manage content-addressable model artifacts")
    art_sub = art_parser.add_subparsers(dest="art_cmd")
    art_sub.add_parser("list", help="List registered model artifacts")
    art_show_p = art_sub.add_parser("show", help="Show artifact files and metadata")
    art_show_p.add_argument("name", help="Artifact name")
    art_show_p.add_argument("--version", default="latest", help="Artifact version")
    art_restore = art_sub.add_parser("restore", help="Verify and restore a complete artifact into a new directory")
    art_restore.add_argument("name")
    art_restore.add_argument("destination")
    art_restore.add_argument("--version", required=True, help="Artifact version tag")
    art_up_p = art_sub.add_parser("upload", help="Upload a file or directory into artifact hub")
    art_up_p.add_argument("name", help="Artifact name")
    art_up_p.add_argument("path", help="Local file or directory path")
    art_up_p.add_argument("--version", default="v1", help="Artifact version tag")

    # fereld cluster
    clust_parser = subparsers.add_parser("cluster", help="Manage cluster and high-availability nodes")
    clust_sub = clust_parser.add_subparsers(dest="clust_cmd")
    clust_sub.add_parser("ha", help="Show control plane HA clustering status and leader election")

    # fereld billing
    bill_parser = subparsers.add_parser("billing", help="Manage cloud credits and multi-tenant wallet")
    bill_sub = bill_parser.add_subparsers(dest="billing_cmd")
    bill_status_p = bill_sub.add_parser("status", help="Show wallet balance and recent transactions")
    bill_status_p.add_argument("--org", default="default-org", help="Organization ID")
    bill_topup_p = bill_sub.add_parser("topup", help="Add credits to wallet")
    bill_topup_p.add_argument("amount", type=float, help="Amount in USD to top up")
    bill_topup_p.add_argument("--org", default="default-org", help="Organization ID")

    # fereld llm
    llm_parser = subparsers.add_parser("llm", help="Manage OpenAI-compatible LLM serving engines")
    llm_sub = llm_parser.add_subparsers(dest="llm_cmd")
    llm_sub.add_parser("list", help="List registered LLM models")

    # fereld sandbox
    sb_parser = subparsers.add_parser("sandbox", help="Manage programmatic agentic sandboxes")
    sb_sub = sb_parser.add_subparsers(dest="sandbox_cmd")
    sb_list_p = sb_sub.add_parser("list", help="List active sandboxes")
    sb_list_p.add_argument("--app", default=None, help="Filter by application name")

    # fereld lora
    lora_parser = subparsers.add_parser("lora", help="Manage dynamic LoRA adapters")
    lora_sub = lora_parser.add_subparsers(dest="lora_cmd")
    lora_sub.add_parser("list", help="List registered LoRA adapters")

    # fereld domain
    dom_parser = subparsers.add_parser("domain", help="Manage custom vanity domains and automated TLS")
    dom_sub = dom_parser.add_subparsers(dest="domain_cmd")
    dom_sub.add_parser("list", help="List custom domains")
    dom_add_p = dom_sub.add_parser("add", help="Connect custom vanity domain")
    dom_add_p.add_argument("domain", help="Domain name (e.g. api.mycompany.com)")
    dom_add_p.add_argument("--app", required=True, help="Target application name")
    dom_add_p.add_argument("--endpoint", required=True, help="Target function or ASGI app")
    dom_rm_p = dom_sub.add_parser("remove", help="Disconnect custom domain")
    dom_rm_p.add_argument("domain", help="Domain name to remove")

    # fereld debug
    debug_parser = subparsers.add_parser("debug", help="Run script with interactive remote post-mortem debugger")
    debug_parser.add_argument("target", help="Script to debug (e.g. app.py)")

    add_host_parser(subparsers)
    add_import_parser(subparsers)

    # Parse known args so trailing flags can pass to fereld run
    args, unknown = parser.parse_known_args()

    if args.command == "host":
        if unknown:
            parser.error("unrecognized hosting arguments: " + " ".join(unknown))
        sys.exit(run_host(args))

    elif args.command == "import":
        sys.exit(run_import(args))

    elif args.command == "test":
        run_tests(args.pattern, args.stop_on_fail)

    elif args.command == "login":
        run_login(args.server, args.token)

    elif args.command == "token":
        if args.token_cmd == "set":
            run_login(server=args.server, token=args.token)
        elif args.token_cmd == "list":
            token_list()
        elif args.token_cmd == "create":
            token_create(args.name, role=args.role, org_id=args.org)
        elif args.token_cmd == "revoke":
            token_revoke(args.key_id)
        else:
            token_parser.print_help()

    elif args.command == "org":
        if args.org_cmd == "list":
            org_list()
        elif args.org_cmd == "create":
            org_create(args.name)
        else:
            org_parser.print_help()

    elif args.command == "usage":
        show_usage(args.app)

    elif args.command == "launch":
        if args.launch_target == "jupyter":
            launch_jupyter(port=args.port, gpu=args.gpu, image=args.image)
        else:
            launch_parser.print_help()

    elif args.command == "workflow":
        if args.wf_cmd == "list":
            workflow_list()
        elif args.wf_cmd == "show":
            workflow_show(args.workflow_id)
        else:
            wf_parser.print_help()

    elif args.command == "metrics":
        show_metrics()

    elif args.command == "autoscale":
        if args.autoscale_cmd == "status":
            autoscale_status()
        elif args.autoscale_cmd == "trigger":
            autoscale_check()
        else:
            as_parser.print_help()

    elif args.command == "artifact":
        if args.art_cmd == "list":
            artifact_list()
        elif args.art_cmd == "show":
            artifact_show(args.name, version=args.version)
        elif args.art_cmd == "restore":
            from .artifact import Artifact
            try:
                restored = Artifact(args.name, args.version).restore(args.destination)
            except (OSError, ValueError) as exc:
                art_parser.error(str(exc))
            print(json.dumps(restored))
        elif args.art_cmd == "upload":
            try:
                artifact_upload(args.name, args.path, version=args.version)
            except (OSError, ValueError, RuntimeError) as exc:
                art_parser.error(str(exc))
        else:
            art_parser.print_help()

    elif args.command == "cluster":
        if args.clust_cmd == "ha":
            cluster_ha_status()
        else:
            clust_parser.print_help()

    elif args.command == "billing":
        if args.billing_cmd == "status":
            billing_status(args.org)
        elif args.billing_cmd == "topup":
            billing_topup(args.amount, org_id=args.org)
        else:
            bill_parser.print_help()

    elif args.command == "llm":
        if args.llm_cmd == "list":
            llm_list()
        else:
            llm_parser.print_help()

    elif args.command == "sandbox":
        if args.sandbox_cmd == "list":
            sandbox_list(args.app)
        else:
            sb_parser.print_help()

    elif args.command == "lora":
        if args.lora_cmd == "list":
            lora_list()
        else:
            lora_parser.print_help()

    elif args.command == "domain":
        if args.domain_cmd == "list":
            domain_list()
        elif args.domain_cmd == "add":
            domain_add(args.domain, args.app, args.endpoint)
        elif args.domain_cmd == "remove":
            domain_remove(args.domain)
        else:
            dom_parser.print_help()

    elif args.command == "debug":
        run_debug(args.target, unknown)

    elif args.command == "run":
        run_script(args.target, unknown)

    elif args.command == "deploy":
        if str(args.script).endswith((".yaml", ".yml")):
            with open(args.script, "r", encoding="utf-8") as fh:
                res = api_request(
                    "/v1/hosting/manifests/apply",
                    method="POST",
                    data={
                        "yaml_content": fh.read(),
                        "dry_run": bool(getattr(args, "dry_run", False)),
                        "repair": bool(getattr(args, "repair", False)),
                        "rollback_on_failure": bool(getattr(args, "rollback_on_failure", False)),
                    },
                )
            print(json.dumps(res, indent=2))
        else:
            deploy_script(args.script)

    elif args.command == "drift":
        sys.exit(manifest_drift_command(args.target, as_json=bool(args.json)))

    elif args.command == "rollback":
        sys.exit(manifest_rollback_command(args.target, yes=bool(args.yes), as_json=bool(args.json)))

    elif args.command == "teardown":
        sys.exit(teardown_command(args.target, delete_data=bool(args.delete_data), yes=bool(args.yes), as_json=bool(args.json)))

    elif args.command == "app":
        if args.app_cmd == "list":
            app_list()
        elif args.app_cmd == "stop":
            app_stop(args.name)
        else:
            app_parser.print_help()

    elif args.command == "cancel":
        task_cancel(args.task_id)

    elif args.command == "ps":
        show_ps()

    elif args.command == "logs":
        asyncio.run(stream_or_show_logs(args.task_id, follow=args.follow))

    elif args.command == "volume":
        if args.volume_cmd == "ls":
            volume_ls(args.name, args.path)
        elif args.volume_cmd == "put":
            volume_put(args.name, args.local_path, args.remote_path)
        elif args.volume_cmd == "get":
            volume_get(args.name, args.remote_path, args.local_path)
        elif args.volume_cmd == "rm":
            volume_rm(args.name, args.remote_path)
        else:
            vol_parser.print_help()

    elif args.command in ("setup", "stop", "worker"):
        if unknown:
            parser.error("unrecognized arguments: " + " ".join(unknown))
        if args.command == "worker":
            from .onboarding import run_worker
            run_worker(args, api_request)
        else:
            from .cluster import manage
            manage(args.command)

    elif args.command == "shell":
        asyncio.run(run_interactive_shell(image=args.image, gpu=args.gpu))

    elif args.command == "tunnel":
        run_tunnel(args.port, image=args.image, gpu=args.gpu)

    elif args.command == "service":
        usage = "usage: fereld service uri (<stack> <service> | --id <service_id>) [--host] [--json]"
        if args.service_cmd != "uri" or (bool(args.service_id) == bool(args.stack or args.service)) \
                or (not args.service_id and not (args.stack and args.service)):
            print(usage)
            sys.exit(2)
        from urllib.parse import quote

        if args.service_id:
            res = api_request(f"/v1/hosting/services/{quote(args.service_id, safe='')}/connection")
        else:
            res = api_request(f"/v1/hosting/manifests/{quote(args.stack, safe='')}/services/{quote(args.service, safe='')}/connection")
        if args.json:
            print(json.dumps(res, indent=2))
        elif args.host:
            if not res.get("host_uri"):
                print("error: the service has no published host port", file=sys.stderr)
                sys.exit(1)
            print(res["host_uri"])
        else:
            print(res["uri"])
    elif args.command == "secret":
        if args.secret_cmd == "set":
            env_vars = {}
            for pair in args.pairs:
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    env_vars[k.strip()] = v.strip()
            api_request("/v1/secrets", method="POST", data={"name": args.name, "env_vars": env_vars})
            print(f"\033[32mSecret '{args.name}' saved!\033[0m Keys: {list(env_vars.keys())}")

        elif args.secret_cmd == "list":
            res = api_request("/v1/secrets")
            secrets = res.get("secrets", [])
            print(f"\n\033[1mFereld Secrets ({len(secrets)})\033[0m")
            for s in secrets:
                print(f"  • \033[36m{s['secret_name']}\033[0m -> Keys: {s['keys']}")
            print()

        elif args.secret_cmd == "delete":
            api_request(f"/v1/secrets/{args.name}", method="DELETE")
            print(f"\033[33mSecret '{args.name}' deleted.\033[0m")

    elif args.command == "scan":
        from .recovery_scanner import scan_compose_project

        res = scan_compose_project(args.target)
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
        else:
            print(f"Status: {res['status']} ({res['compose_file']})")
            print(f"Databases: {', '.join(res['databases']) or 'none'}")
            print(f"AI Services: {', '.join(res['ai_services']) or 'none'}")
            for w in res["warnings"]:
                print(f"  [warn] {w}")

    elif args.command == "report":
        from .recovery_scanner import render_recovery_report, scan_compose_project

        scan_res = scan_compose_project(args.target)
        out_txt = render_recovery_report(scan_res, fmt="json" if getattr(args, "json", False) else "markdown")
        if getattr(args, "out", ""):
            with open(args.out, "w", encoding="utf-8") as fh:
                fh.write(out_txt + "\n")
            print(f"Wrote recovery report to {args.out}")
        else:
            print(out_txt)

    elif args.command == "verify-ai":
        from pathlib import Path
        from .ai_reliability import render_ai_verification_report, verify_ai_suite, write_evidence

        try:
            paths = [Path(x).resolve() for x in (args.suite, args.baseline, args.approve_baseline, args.out, args.metrics_out) if x]
            if len(set(paths)) != len(paths):
                raise ValueError("Output overlaps inputs")
            res = verify_ai_suite(
                args.suite, history_dir=args.history_dir or None, webhook_url=args.webhook or None,
                save_history=not args.no_history, accept_removed=args.accept_removed, repeat=args.repeat,
                baseline=args.baseline, approve_baseline=args.approve_baseline, release=args.release,
            )
        except Exception:
            sys.exit("Verification blocked. Check suite, approval, repetition count and endpoint configuration.")
        fmt = "json" if getattr(args, "json", False) else ("html" if getattr(args, "html", False) else "markdown")
        if args.metrics_out:
            write_evidence(Path(args.metrics_out), render_ai_verification_report(res, fmt="prometheus") + "\n")
        out_txt = render_ai_verification_report(res, fmt=fmt)
        if getattr(args, "out", ""):
            write_evidence(Path(args.out), out_txt + "\n")
            print(f"Wrote AI reliability report to {args.out}")
        else:
            print(out_txt)
        if not res.get("passed"):
            sys.exit(1)

    elif args.command == "agency-summary":
        from .ai_reliability import summarize_agency_history

        rows = summarize_agency_history(getattr(args, "history_dir", "") or None)
        if getattr(args, "json", False):
            print(json.dumps(rows, indent=2))
        elif not rows:
            print("No AI verification history found.")
        else:
            print("| Suite | Status | Passed | p95 Latency | Regressions |")
            print("| --- | --- | --- | --- | --- |")
            for r in rows:
                st = "PASS" if r["passed"] else "FAIL"
                print(f"| {r['suite']} | {st} | {r['passed_count']}/{r['total']} | {r['p95_latency_ms']}ms | {r['regressions']} |")

    elif args.command == "init":
        from fereld_server.manifest import STACK_TEMPLATES

        if getattr(args, "list", False):
            for k, v in STACK_TEMPLATES.items():
                print(f"{k:<24} {v['title']} ({v['target_users']})")
            return
        target = os.path.abspath("fereld.yaml")
        tpl_key = getattr(args, "template", "").strip()
        if tpl_key:
            if tpl_key not in STACK_TEMPLATES:
                print(f"Unknown template '{tpl_key}'. Available: {', '.join(STACK_TEMPLATES.keys())}")
                sys.exit(2)
            content = STACK_TEMPLATES[tpl_key]["yaml"]
        else:
            content = (
                "version: '1'\nname: private-ai-app\nservices:\n  database:\n    template: postgres\n"
                "  backend:\n    port: 8000\n    depends_on: [database]\npolicies:\n  network: private\n  cloud_spending: disabled\n"
            )
        try:
            with open(target, "x", encoding="utf-8") as fh:
                fh.write(content)
        except FileExistsError:
            print(f"fereld.yaml already exists at {target}")
        else:
            print(f"Created {target}")

    elif args.command == "doctor":
        if args.host_project or args.database:
            from .doctor import print_recovery_diagnostics

            sys.exit(print_recovery_diagnostics(args.host_project, args.database))
        from .doctor import print_diagnostics

        print_diagnostics(config.control_plane_url, as_json=args.json)

    elif args.command == "plan":
        with open(args.manifest, "r", encoding="utf-8") as fh:
            res = api_request("/v1/hosting/manifests/apply", method="POST", data={"yaml_content": fh.read(), "dry_run": True})
        print(json.dumps(res, indent=2))

    elif args.command == "status":
        res = api_request("/api/status")
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
            return
        print("\n\033[1mFereld Cluster Status\033[0m")
        print(f"  • Active Workers: {res.get('total_workers', 0)}")
        print(f"  • Total Tasks:    {res.get('total_tasks', 0)}")
        print(f"  • Web Endpoints:  {res.get('total_endpoints', 0)}")
        print(f"  • Cron Jobs:      {res.get('total_cron', 0)}")
        workers = res.get("workers", [])
        if not workers:
            print("  No workers connected. Join one with: fereld worker join --server <CONTROL_PLANE_URL>")
        for w in workers:
            gpus = [g.get("name") for g in w.get("gpus", [])]
            gpu_str = f" | GPUs: {gpus}" if gpus else " | Mode: CPU"
            region_str = f" | Region: \033[32m{w.get('region', 'local')}\033[0m"
            lat_str = ""
            print(f"    - Worker: \033[33m{w['worker_id']}\033[0m ({w['hostname']}) [active: {w.get('active_tasks', 0)}/{w.get('max_containers', 4)}]{region_str}{lat_str}{gpu_str}")
        recent_tasks = res.get("tasks", [])[-5:]
        if recent_tasks:
            print("  • Recent Tasks:")
            for t in reversed(recent_tasks):
                tid = t.get("task_id", "")[:8]
                print(f"    - {tid} | {t.get('status')} | {t.get('app_name')}/{t.get('function_name')} | worker={t.get('worker_id') or 'queued'} | attempts={t.get('attempt_count', 1)}")
        print()
    else:
        parser.print_help()

if __name__ == "__main__":
    main()
