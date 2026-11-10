import argparse
import asyncio
import json
import os
import sys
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
            # Check if running in a real TTY on Unix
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

    # Load module dynamically
    module_name = f"openmodal_deploy_{os.path.splitext(os.path.basename(abs_path))[0]}"
    spec = importlib.util.spec_from_file_location(module_name, abs_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module

    # Add script dir to sys.path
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
        
        # Endpoints
        if app.registered_endpoints:
            print(f"  \033[36m🌐 Web Endpoints ({len(app.registered_endpoints)}):\033[0m")
            for ep_name, ep_body in app.registered_endpoints.items():
                url = f"{config.control_plane_url}/web/{app.name}/{ep_name}"
                method = ep_body.get("method", "POST")
                print(f"    • {method} \033[4m{url}\033[0m (Scale-to-zero live)")
        
        # Crons
        if app.registered_crons:
            print(f"  \033[35m⏰ Scheduled Cron Jobs ({len(app.registered_crons)}):\033[0m")
            for cron_name, cron_body in app.registered_crons.items():
                stype = cron_body.get("schedule_type")
                expr = cron_body.get("schedule_expr")
                desc = f"every {expr}s" if stype == "PERIOD" else f"cron({expr})"
                print(f"    • {app.name}/{cron_name} -> \033[1m{desc}\033[0m")

        # Functions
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

def main():
    parser = argparse.ArgumentParser(prog="openmodal", description="OpenModal CLI - Serverless Compute")
    subparsers = parser.add_subparsers(dest="command")

    # openmodal deploy
    deploy_parser = subparsers.add_parser("deploy", help="Deploy an OpenModal app script permanently to the control plane")
    deploy_parser.add_argument("script", help="Path to Python script containing OpenModal App (e.g. app.py)")

    # openmodal shell
    shell_parser = subparsers.add_parser("shell", help="Launch an interactive terminal shell inside a remote container")
    shell_parser.add_argument("--image", default="python:3.10-slim", help="Container base image")
    shell_parser.add_argument("--gpu", default="false", help="Request GPU hardware (e.g. apple, 4090, a100, true)")

    # openmodal secret
    secret_parser = subparsers.add_parser("secret", help="Manage encrypted environment secrets")
    secret_sub = secret_parser.add_subparsers(dest="secret_cmd")

    # secret set
    set_parser = secret_sub.add_parser("set", help="Create or update a secret")
    set_parser.add_argument("name", help="Secret name (e.g. huggingface-key)")
    set_parser.add_argument("pairs", nargs="+", help="KEY=VALUE pairs (e.g. HF_TOKEN=hf_xxx)")

    # secret list
    secret_sub.add_parser("list", help="List all named secrets")

    # secret delete
    del_parser = secret_sub.add_parser("delete", help="Delete a secret")
    del_parser.add_argument("name", help="Secret name to delete")

    # openmodal status
    subparsers.add_parser("status", help="Show cluster status, workers, and tasks")

    args = parser.parse_args()

    if args.command == "deploy":
        deploy_script(args.script)

    elif args.command == "shell":
        asyncio.run(run_interactive_shell(image=args.image, gpu=args.gpu))

    elif args.command == "secret":
        if args.secret_cmd == "set":
            env_vars = {}
            for pair in args.pairs:
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    env_vars[k.strip()] = v.strip()
            res = api_request("/v1/secrets", method="POST", data={"name": args.name, "env_vars": env_vars})
            print(f"\033[32m✔ Secret '{args.name}' saved!\033[0m Keys: {list(env_vars.keys())}")

        elif args.secret_cmd == "list":
            res = api_request("/v1/secrets")
            secrets = res.get("secrets", [])
            print(f"\n🔐 \033[1mOpenModal Secrets ({len(secrets)})\033[0m")
            for s in secrets:
                print(f"  • \033[36m{s['secret_name']}\033[0m -> Keys: {s['keys']}")
            print()

        elif args.secret_cmd == "delete":
            res = api_request(f"/v1/secrets/{args.name}", method="DELETE")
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

