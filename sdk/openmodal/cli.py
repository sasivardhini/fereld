import argparse
import asyncio
import io
import json
import os
import subprocess
import sys
from typing import Optional
import urllib.request
import urllib.error
import websockets
from .config import config

def api_request(path: str, method: str = "GET", data: dict = None):
    url = f"{config.control_plane_url}{path}"
    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
        "User-Agent": "OpenModal-CLI"
    }
    body = json.dumps(data).encode("utf-8") if data else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            return json.loads(res.read().decode())
    except urllib.error.HTTPError as e:
        print(f"\033[31m[Error {e.code}]\033[0m {e.read().decode()}")
        sys.exit(1)
    except Exception as e:
        print(f"\033[31m[Connection Error]\033[0m Could not connect to {config.control_plane_url}: {e}")
        sys.exit(1)

async def run_interactive_shell(image: str, gpu: str):
    ws_url = f"{config.ws_url}/ws/shell?token={config.api_key}&image={image}&gpu={gpu}"
    print(f"\033[36m⚡ [OpenModal]\033[0m Connecting interactive shell (image: \033[1m{image}\033[0m)...")

    try:
        async with websockets.connect(ws_url) as ws:
            is_tty = sys.stdin.isatty()
            old_settings = None

            if is_tty and os.name == "posix":
                import termios
                import tty
                old_settings = termios.tcgetattr(sys.stdin)
                tty.setraw(sys.stdin.fileno())

            loop = asyncio.get_running_loop()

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
                print("\r\n\033[33m[OpenModal Shell Closed]\033[0m\r\n")

    except Exception as e:
        print(f"\033[31m[Shell Error]\033[0m {e}")

def deploy_script(script_path: str):
    import importlib.util
    abs_path = os.path.abspath(script_path)
    if not os.path.exists(abs_path):
        print(f"\033[31m[Deploy Error]\033[0m File not found: {script_path}")
        sys.exit(1)

    print(f"\033[36m🚀 [OpenModal Deploy]\033[0m Inspecting \033[1m{os.path.basename(abs_path)}\033[0m...")

    module_name = f"openmodal_deploy_{os.path.splitext(os.path.basename(abs_path))[0]}"
    spec = importlib.util.spec_from_file_location(module_name, abs_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module

    script_dir = os.path.dirname(abs_path)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)

    try:
        spec.loader.exec_module(module)
    except Exception as e:
        print(f"\033[31m[Deploy Error]\033[0m Failed executing {script_path}: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

    from .app import App
    apps = [v for v in module.__dict__.values() if isinstance(v, App)]
    if not apps:
        print(f"\033[33m⚠️ No OpenModal App instance found in {script_path}!\033[0m")
        return

    for app in apps:
        print(f"\n🎉 \033[1m\033[32mSuccessfully Deployed App:\033[0m \033[1m{app.name}\033[0m")

        if app.registered_endpoints:
            print(f"  \033[36m🌐 Web Endpoints ({len(app.registered_endpoints)}):\033[0m")
            for ep_name, ep_body in app.registered_endpoints.items():
                url = f"{config.control_plane_url}/web/{app.name}/{ep_name}"
                method = ep_body.get("method", "POST")
                auth_tag = " [Protected: Bearer Auth]" if ep_body.get("auth") else " [Public]"
                print(f"    • {method} \033[4m{url}\033[0m{auth_tag} (Scale-to-zero live)")

        if app.registered_crons:
            print(f"  \033[35m⏰ Scheduled Cron Jobs ({len(app.registered_crons)}):\033[0m")
            for cron_name, cron_body in app.registered_crons.items():
                stype = cron_body.get("schedule_type")
                expr = cron_body.get("schedule_expr")
                desc = f"every {expr}s" if stype == "PERIOD" else f"cron({expr})"
                print(f"    • {app.name}/{cron_name} -> \033[1m{desc}\033[0m")

        if app.registered_functions:
            print(f"  \033[33m⚡ Serverless Functions ({len(app.registered_functions)}):\033[0m")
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
    print(f"\n📁 \033[1mVolume: {vol_name}\033[0m (Path: /{path.lstrip('/')}) [{len(files)} items]")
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
            "User-Agent": "OpenModal-CLI"
        },
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=30) as res:
        print(f"\033[32m✔ Successfully uploaded\033[0m {local_path} ({len(file_bytes):,} B) -> \033[36m{vol_name}:{dest}\033[0m")

def volume_get(vol_name: str, remote_path: str, local_path: str):
    url = f"{config.control_plane_url}/v1/volumes/{vol_name}/download?path={remote_path}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {config.api_key}", "User-Agent": "OpenModal-CLI"})
    with urllib.request.urlopen(req, timeout=30) as res:
        content = res.read()
    dest = os.path.abspath(os.path.expanduser(local_path))
    if os.path.isdir(dest):
        dest = os.path.join(dest, os.path.basename(remote_path))
    with open(dest, "wb") as f:
        f.write(content)
    print(f"\033[32m✔ Downloaded\033[0m \033[36m{vol_name}:{remote_path}\033[0m -> {dest} ({len(content):,} B)")

def volume_rm(vol_name: str, remote_path: str):
    api_request(f"/v1/volumes/{vol_name}/file?path={remote_path}", method="DELETE")
    print(f"\033[33m✔ Deleted\033[0m \033[36m{vol_name}:{remote_path}\033[0m")

def show_ps():
    res = api_request("/api/ps")
    tasks = res.get("active_tasks", [])
    print(f"\n⚡ \033[1mOpenModal Active Tasks & Containers ({len(tasks)})\033[0m")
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
    print(f"\n📜 \033[1mLogs for Task {task_id[:8]}\033[0m [Status: {status}]")
    print("-" * 60)
    for line in logs:
        sys.stdout.write(line)
    sys.stdout.flush()

    if follow and status in ("QUEUED", "RUNNING"):
        print("\033[36m⚡ Streaming live logs (--follow)...\033[0m")
        ws_url = f"{config.ws_url}/v1/tasks/{task_id}/stream?token={config.api_key}"
        try:
            async with websockets.connect(ws_url) as ws:
                while True:
                    raw = await ws.recv()
                    data = json.loads(raw)
                    if data.get("type") == "log":
                        sys.stdout.write(data.get("data", ""))
                        sys.stdout.flush()
                    elif data.get("type") in ("done", "error"):
                        break
        except Exception:
            pass
    print()

def run_script(target: str, raw_args: list):
    import importlib.util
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

    mod_name = f"openmodal_run_{os.path.splitext(os.path.basename(abs_path))[0]}"
    spec = importlib.util.spec_from_file_location(mod_name, abs_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    s_dir = os.path.dirname(abs_path)
    if s_dir not in sys.path:
        sys.path.insert(0, s_dir)

    try:
        spec.loader.exec_module(mod)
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
            if ann == int:
                cast_kwargs[k] = int(v)
            elif ann == float:
                cast_kwargs[k] = float(v)
            elif ann == bool and isinstance(v, str):
                cast_kwargs[k] = v.lower() in ("true", "1", "yes")
            else:
                cast_kwargs[k] = v
        else:
            cast_kwargs[k] = v

    fn_display = getattr(actual_fn, '__name__', 'entrypoint')
    print(f"\033[36m⚡ [openmodal run]\033[0m Invoking \033[1m{fn_display}\033[0m with {cast_kwargs}...")
    if isinstance(target_fn, RemoteFunction):
        res = target_fn.remote(**cast_kwargs)
    else:
        res = target_fn(**cast_kwargs)

    if res is not None:
        print(f"\n✔ Result: {res}")

def app_list():
    res = api_request("/v1/apps")
    apps = res.get("apps", [])
    print(f"\n📦 \033[1mOpenModal Deployed Apps ({len(apps)})\033[0m")
    if not apps:
        print("  (No apps deployed currently. Deploy one with: openmodal deploy <file.py>)")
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
    print(f"\033[33m✔ Deployed app '{app_name}' stopped and undeployed.\033[0m")
    if res.get("removed_endpoints"):
        print(f"  • Removed endpoints: {res['removed_endpoints']}")
    if res.get("removed_crons"):
        print(f"  • Cancelled crons:   {res['removed_crons']}")

def task_cancel(task_id: str):
    res = api_request(f"/v1/tasks/{task_id}/cancel", method="POST")
    status = res.get("status")
    if status == "canceled":
        print(f"\033[33m✔ Task {task_id[:8]} canceled successfully.\033[0m")
    elif status == "already_finished":
        print(f"\033[36mℹ Task {task_id[:8]} was already finished ({res.get('current_status')}).\033[0m")
    else:
        print(f"Response: {res}")

def run_worker_join(server: str, token: str, max_containers: int, gpus: str):
    import subprocess
    worker_script = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "agent", "worker.py"))
    cmd = [
        sys.executable, worker_script,
        "--server", server,
        "--token", token,
        "--max-containers", str(max_containers)
    ]
    env = os.environ.copy()
    if gpus:
        env["OPENMODAL_GPUS"] = gpus
    print(f"🔌 Joining OpenModal Cluster at \033[36m{server}\033[0m (max containers: {max_containers})...")
    try:
        subprocess.run(cmd, env=env)
    except KeyboardInterrupt:
        print("\n[Worker Stopped]")

def run_tunnel(port: int, image: str = "python:3.10-slim", gpu: str = "false"):
    from .app import App
    app = App("cli-tunnel")

    @app.function(image=image, gpu=gpu, ports=[port], timeout=3600)
    def _tunnel_server():
        import http.server
        import socketserver
        print(f"⚡ [OpenModal Tunnel] Serving on port {port} inside container...", flush=True)
        Handler = http.server.SimpleHTTPRequestHandler
        with socketserver.TCPServer(("", port), Handler) as httpd:
            httpd.serve_forever()

    print(f"🔗 [OpenModal Tunnel] Forwarding container port \033[36m{port}\033[0m to \033[32mhttp://localhost:{port}\033[0m...")
    _tunnel_server.remote()

def run_login(server: Optional[str] = None, token: Optional[str] = None):
    from pathlib import Path
    import json

    config_dir = Path.home() / ".openmodal"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_file = config_dir / "config.json"

    if not server:
        default_srv = config.control_plane_url or "http://localhost:8080"
        server = input(f"Enter OpenModal Control Plane URL [{default_srv}]: ").strip() or default_srv

    if not token:
        default_tok = config.api_key or "dev-secret-key"
        token = input(f"Enter OpenModal API Key [{default_tok}]: ").strip() or default_tok

    data = {
        "control_plane_url": server.rstrip("/"),
        "api_key": token
    }
    config_file.write_text(json.dumps(data, indent=2))
    os.chmod(config_file, 0o600)
    print(f"\033[32m✔ Authenticated successfully!\033[0m Configuration saved to \033[1m{config_file}\033[0m")

def launch_jupyter(port: int = 8888, gpu: str = "apple", image: str = "python:3.10-slim"):
    import webbrowser
    from .app import App
    from .image import Image

    print(f"🪐 Launching OpenModal Jupyter Lab (GPU: \033[33m{gpu}\033[0m, Port: \033[36m{port}\033[0m)...")
    img = Image.debian_slim().pip_install("jupyterlab")
    app = App("jupyter-service")

    token = "openmodal"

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
        print(f"⚡ [Jupyter Lab] Running on 0.0.0.0:{port} inside container...", flush=True)
        subprocess.run(cmd)

    url = f"http://localhost:{port}/lab?token={token}"
    print("=" * 72)
    print("🪐 OpenModal GPU Jupyter Lab Server Active!")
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

def main():
    parser = argparse.ArgumentParser(prog="openmodal", description="OpenModal CLI - Serverless Compute")
    subparsers = parser.add_subparsers(dest="command")

    # openmodal run <script.py> [--args...]
    run_parser = subparsers.add_parser("run", help="Run a function or local entrypoint with CLI arguments")
    run_parser.add_argument("target", help="Script to run (e.g. app.py or app.py::my_func)")

    # openmodal deploy
    deploy_parser = subparsers.add_parser("deploy", help="Deploy an OpenModal app script permanently to the control plane")
    deploy_parser.add_argument("script", help="Path to Python script containing OpenModal App (e.g. app.py)")

    # openmodal app
    app_parser = subparsers.add_parser("app", help="Manage deployed OpenModal apps")
    app_sub = app_parser.add_subparsers(dest="app_cmd")
    app_sub.add_parser("list", help="List all deployed apps, webhooks, and cron jobs")
    app_stop_p = app_sub.add_parser("stop", help="Stop and undeploy an app")
    app_stop_p.add_argument("name", help="Name of app to undeploy")

    # openmodal cancel <task_id>
    cancel_parser = subparsers.add_parser("cancel", help="Cancel a running or queued task")
    cancel_parser.add_argument("task_id", help="Task ID to cancel")

    # openmodal ps
    subparsers.add_parser("ps", help="List active running tasks and containers across cluster")

    # openmodal logs <task_id>
    logs_parser = subparsers.add_parser("logs", help="Display or stream execution logs for a task")
    logs_parser.add_argument("task_id", help="Task ID to inspect")
    logs_parser.add_argument("--follow", "-f", action="store_true", help="Stream logs live over WebSocket")

    # openmodal volume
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

    # openmodal worker join
    worker_parser = subparsers.add_parser("worker", help="Worker agent cluster management")
    worker_sub = worker_parser.add_subparsers(dest="worker_cmd")
    w_join = worker_sub.add_parser("join", help="Connect this machine to an OpenModal control plane as a worker node")
    w_join.add_argument("--server", default="http://localhost:8080", help="Control Plane URL")
    w_join.add_argument("--token", default="cluster-secret-token", help="Cluster authentication token")
    w_join.add_argument("--max-containers", type=int, default=4, help="Max concurrent container executions")
    w_join.add_argument("--gpus", default="", help="Override GPU names (e.g. 'NVIDIA RTX 4090:24576')")

    # openmodal shell
    shell_parser = subparsers.add_parser("shell", help="Launch an interactive terminal shell inside a remote container")
    shell_parser.add_argument("--image", default="python:3.10-slim", help="Container base image")
    shell_parser.add_argument("--gpu", default="false", help="Request GPU hardware (e.g. apple, 4090, a100, true)")

    # openmodal tunnel
    tunnel_parser = subparsers.add_parser("tunnel", help="Forward a remote container port to localhost")
    tunnel_parser.add_argument("port", type=int, help="Port to expose/forward (e.g. 8000)")
    tunnel_parser.add_argument("--image", default="python:3.10-slim", help="Container base image")
    tunnel_parser.add_argument("--gpu", default="false", help="Request GPU hardware")

    # openmodal secret
    secret_parser = subparsers.add_parser("secret", help="Manage encrypted environment secrets")
    secret_sub = secret_parser.add_subparsers(dest="secret_cmd")

    set_parser = secret_sub.add_parser("set", help="Create or update a secret")
    set_parser.add_argument("name", help="Secret name (e.g. huggingface-key)")
    set_parser.add_argument("pairs", nargs="+", help="KEY=VALUE pairs (e.g. HF_TOKEN=hf_xxx)")

    secret_sub.add_parser("list", help="List all named secrets")

    del_parser = secret_sub.add_parser("delete", help="Delete a secret")
    del_parser.add_argument("name", help="Secret name to delete")

    # openmodal status
    subparsers.add_parser("status", help="Show cluster status, workers, and tasks")

    # openmodal test [pattern]
    test_parser = subparsers.add_parser("test", help="Run OpenModal regression test suite across examples")
    test_parser.add_argument("pattern", nargs="?", default="*", help="Pattern filter for examples (e.g. 01*, *gpu*)")
    test_parser.add_argument("--stop-on-fail", action="store_true", help="Stop execution immediately on first failure")

    # openmodal login [--server URL] [--token KEY]
    login_parser = subparsers.add_parser("login", help="Authenticate with OpenModal Control Plane and save credentials")
    login_parser.add_argument("--server", default=None, help="OpenModal control plane URL (default: http://localhost:8080)")
    login_parser.add_argument("--token", default=None, help="API Key / Token for OpenModal")

    # openmodal token set <token>
    token_parser = subparsers.add_parser("token", help="Manage authentication token")
    token_sub = token_parser.add_subparsers(dest="token_cmd")
    token_set = token_sub.add_parser("set", help="Set authentication token")
    token_set.add_argument("token", help="OpenModal API Key / Token")
    token_set.add_argument("--server", default=None, help="OpenModal control plane URL")

    # openmodal launch jupyter [--port 8888] [--gpu apple] [--image python:3.10-slim]
    launch_parser = subparsers.add_parser("launch", help="Launch interactive developer services (e.g. jupyter)")
    launch_sub = launch_parser.add_subparsers(dest="launch_target")
    jupyter_parser = launch_sub.add_parser("jupyter", help="Launch one-click GPU Jupyter Lab notebook")
    jupyter_parser.add_argument("--port", type=int, default=8888, help="Port to forward jupyter notebook to")
    jupyter_parser.add_argument("--gpu", default="apple", help="GPU hardware device (apple, 4090, a100, true, false)")
    jupyter_parser.add_argument("--image", default="python:3.10-slim", help="Container base image")

    # Parse known args so trailing flags can pass to openmodal run
    args, unknown = parser.parse_known_args()

    if args.command == "test":
        run_tests(args.pattern, args.stop_on_fail)

    elif args.command == "login":
        run_login(args.server, args.token)

    elif args.command == "token":
        if args.token_cmd == "set":
            run_login(server=args.server, token=args.token)
        else:
            token_parser.print_help()

    elif args.command == "launch":
        if args.launch_target == "jupyter":
            launch_jupyter(port=args.port, gpu=args.gpu, image=args.image)
        else:
            launch_parser.print_help()

    elif args.command == "run":
        run_script(args.target, unknown)

    elif args.command == "deploy":
        deploy_script(args.script)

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

    elif args.command == "worker":
        if args.worker_cmd == "join":
            run_worker_join(args.server, args.token, args.max_containers, args.gpus)
        else:
            worker_parser.print_help()

    elif args.command == "shell":
        asyncio.run(run_interactive_shell(image=args.image, gpu=args.gpu))

    elif args.command == "tunnel":
        run_tunnel(args.port, image=args.image, gpu=args.gpu)

    elif args.command == "secret":
        if args.secret_cmd == "set":
            env_vars = {}
            for pair in args.pairs:
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    env_vars[k.strip()] = v.strip()
            api_request("/v1/secrets", method="POST", data={"name": args.name, "env_vars": env_vars})
            print(f"\033[32m✔ Secret '{args.name}' saved!\033[0m Keys: {list(env_vars.keys())}")

        elif args.secret_cmd == "list":
            res = api_request("/v1/secrets")
            secrets = res.get("secrets", [])
            print(f"\n🔐 \033[1mOpenModal Secrets ({len(secrets)})\033[0m")
            for s in secrets:
                print(f"  • \033[36m{s['secret_name']}\033[0m -> Keys: {s['keys']}")
            print()

        elif args.secret_cmd == "delete":
            api_request(f"/v1/secrets/{args.name}", method="DELETE")
            print(f"\033[33m✔ Secret '{args.name}' deleted.\033[0m")

    elif args.command == "status":
        res = api_request("/api/status")
        print("\n⚡ \033[1mOpenModal Cluster Status\033[0m")
        print(f"  • Active Workers: {res.get('total_workers', 0)}")
        print(f"  • Total Tasks:    {res.get('total_tasks', 0)}")
        print(f"  • Web Endpoints:  {res.get('total_endpoints', 0)}")
        print(f"  • Cron Jobs:      {res.get('total_cron', 0)}")
        for w in res.get("workers", []):
            gpus = [g.get("name") for g in w.get("gpus", [])]
            gpu_str = f" | GPUs: {gpus}" if gpus else " | Mode: CPU"
            print(f"    - Worker: \033[33m{w['worker_id']}\033[0m ({w['hostname']}) [active: {w.get('active_tasks', 0)}/{w.get('max_containers', 4)}]{gpu_str}")
        print()
    else:
        parser.print_help()

if __name__ == "__main__":
    main()
