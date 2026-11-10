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

def main():
    parser = argparse.ArgumentParser(prog="openmodal", description="OpenModal CLI - Serverless Compute")
    subparsers = parser.add_subparsers(dest="command")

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

    if args.command == "shell":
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
