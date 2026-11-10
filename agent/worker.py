import argparse
import asyncio
import base64
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import uuid
import docker
import websockets

RUNNER_SCRIPT = """# OpenModal Container Runner
import sys
import os
sys.path.insert(0, "/workspace")

import cloudpickle
import traceback

def main():
    try:
        with open("/workspace/payload.pkl", "rb") as f:
            data = cloudpickle.load(f)

        func = data["func"]
        args = data.get("args", ())
        kwargs = data.get("kwargs", {})

        # Execute target function
        result = func(*args, **kwargs)

        with open("/workspace/result.pkl", "wb") as f:
            cloudpickle.dump(result, f)

        sys.exit(0)
    except Exception as e:
        print("\\n[Container Exception Caught]:", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()
"""

def detect_hardware():
    """Detects available system specs (CPUs, RAM, GPUs)."""
    hostname = socket.gethostname()
    cpu_count = os.cpu_count() or 1
    ram_gb = 8.0

    # Try psutil for exact RAM
    try:
        import psutil
        ram_gb = round(psutil.virtual_memory().total / (1024 ** 3), 1)
    except Exception:
        pass

    gpus = []
    # Check for NVIDIA GPUs via nvidia-smi
    try:
        smi = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True
        )
        if smi.returncode == 0:
            for line in smi.stdout.strip().split("\n"):
                if line.strip():
                    parts = line.split(",")
                    name = parts[0].strip()
                    mem = parts[1].strip() if len(parts) > 1 else "Unknown"
                    gpus.append({"name": name, "memory_mb": mem})
    except Exception:
        pass

    return {
        "hostname": hostname,
        "cpu_count": cpu_count,
        "ram_gb": ram_gb,
        "gpus": gpus
    }

class OpenModalWorker:
    def __init__(self, server_url: str, token: str, worker_id: str = None):
        self.server_url = server_url.rstrip("/")
        self.token = token
        self.worker_id = worker_id or f"node-{uuid.uuid4().hex[:8]}"
        self.docker_client = docker.from_env()
        self.specs = detect_hardware()

    @property
    def ws_url(self) -> str:
        if self.server_url.startswith("https://"):
            base = "wss://" + self.server_url[len("https://"):]
        elif self.server_url.startswith("http://"):
            base = "ws://" + self.server_url[len("http://"):]
        else:
            base = f"ws://{self.server_url}"
        return f"{base}/ws/worker?token={self.token}"

    async def run(self):
        print(f"\033[36m⚡ [OpenModal Worker Agent]\033[0m ID: \033[1m{self.worker_id}\033[0m")
        print(f"🖥️  Host: {self.specs['hostname']} | CPUs: {self.specs['cpu_count']} | RAM: {self.specs['ram_gb']}GB")
        if self.specs["gpus"]:
            print(f"🎮 GPUs Detected: {len(self.specs['gpus'])}x {self.specs['gpus'][0]['name']}")
        else:
            print("🎮 GPUs Detected: None (CPU Mode)")
        print(f"🔗 Connecting to Control Plane: {self.server_url} ...")

        retry_delay = 2
        while True:
            try:
                async with websockets.connect(self.ws_url, ping_interval=20, ping_timeout=20) as ws:
                    print("\033[32m✔ Connected to Control Plane!\033[0m Registered as available worker.")
                    retry_delay = 2

                    # 1. Send Handshake
                    handshake = {
                        "type": "REGISTER",
                        "worker_id": self.worker_id,
                        "hostname": self.specs["hostname"],
                        "cpu_count": self.specs["cpu_count"],
                        "ram_gb": self.specs["ram_gb"],
                        "gpus": self.specs["gpus"]
                    }
                    await ws.send(json.dumps(handshake))

                    # 2. Start heartbeat & message loop
                    heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws))
                    try:
                        async for msg_raw in ws:
                            msg = json.loads(msg_raw)
                            if msg.get("type") == "RUN_TASK":
                                # Handle execution in background task
                                asyncio.create_task(self._execute_task(ws, msg))
                    finally:
                        heartbeat_task.cancel()

            except (websockets.exceptions.ConnectionClosed, ConnectionRefusedError) as e:
                print(f"\033[33m⚠ Disconnected from Control Plane ({e}). Retrying in {retry_delay}s...\033[0m")
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 1.5, 30)
            except Exception as e:
                print(f"\033[31m[Worker Error]\033[0m {e}")
                await asyncio.sleep(retry_delay)

    async def _heartbeat_loop(self, ws):
        while True:
            await asyncio.sleep(10)
            try:
                await ws.send(json.dumps({"type": "HEARTBEAT"}))
            except Exception:
                break

    async def _execute_task(self, ws, task_data: dict):
        task_id = task_data["task_id"]
        image = task_data.get("image", "python:3.10-slim")
        image_recipe = task_data.get("image_recipe")
        volumes_cfg = task_data.get("volumes", {})
        use_gpu = task_data.get("gpu", False)
        payload_b64 = task_data["payload_b64"]

        print(f"\n⚡ [Task Received] {task_id[:8]} ({task_data.get('app_name')}/{task_data.get('function_name')})")

        loop = asyncio.get_running_loop()

        # 1. Custom Image Build / Cache Check
        if image_recipe and "dockerfile" in image_recipe:
            target_tag = image_recipe.get("tag", image)
            # Check if image already exists locally
            image_exists = False
            try:
                self.docker_client.images.get(target_tag)
                image_exists = True
            except docker.errors.ImageNotFound:
                image_exists = False

            if not image_exists:
                await ws.send(json.dumps({
                    "type": "LOG",
                    "task_id": task_id,
                    "data": f"🔨 [Worker] Building custom container layer (\033[36m{target_tag}\033[0m)...\n"
                }))
                dockerfile_content = image_recipe["dockerfile"]
                
                def _build_image_sync():
                    dockerfile_io = io.BytesIO(dockerfile_content.encode("utf-8"))
                    img, _ = self.docker_client.images.build(
                        fileobj=dockerfile_io,
                        tag=target_tag,
                        rm=True
                    )
                    return img

                await loop.run_in_executor(None, _build_image_sync)
                await ws.send(json.dumps({
                    "type": "LOG",
                    "task_id": task_id,
                    "data": f"✔ [Worker] Image built & cached locally: \033[32m{target_tag}\033[0m\n"
                }))
            image = target_tag

        # 2. Setup Persistent Volumes
        volume_mounts = {}
        for container_path, vol_meta in volumes_cfg.items():
            vol_name = vol_meta.get("name", "default")
            host_vol_dir = os.path.abspath(f"/tmp/openmodal_volumes/{vol_name}")
            os.makedirs(host_vol_dir, exist_ok=True)
            volume_mounts[host_vol_dir] = {"bind": container_path, "mode": "rw"}

        # 3. Prepare temporary directory on host
        workdir = os.path.abspath(f"/tmp/openmodal_runs/{task_id}")
        os.makedirs(workdir, exist_ok=True)
        volume_mounts[workdir] = {"bind": "/workspace", "mode": "rw"}

        try:
            # Inject cloudpickle runtime into the container workspace
            import cloudpickle
            cp_src = os.path.dirname(cloudpickle.__file__)
            shutil.copytree(cp_src, os.path.join(workdir, "cloudpickle"), dirs_exist_ok=True)

            # Inject openmodal SDK into container
            sdk_src = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "sdk", "openmodal"))
            if os.path.exists(sdk_src):
                shutil.copytree(sdk_src, os.path.join(workdir, "openmodal"), dirs_exist_ok=True)

            # Write payload & runner script
            payload_bytes = base64.b64decode(payload_b64)
            with open(os.path.join(workdir, "payload.pkl"), "wb") as f:
                f.write(payload_bytes)

            with open(os.path.join(workdir, "runner.py"), "w") as f:
                f.write(RUNNER_SCRIPT)

            # Send initialization log to user
            await ws.send(json.dumps({
                "type": "LOG",
                "task_id": task_id,
                "data": f"📦 [Worker] Booting container with image \033[1m{image}\033[0m...\n"
            }))

            # GPU configuration if requested and available
            device_requests = []
            if use_gpu and self.specs["gpus"]:
                device_requests = [docker.types.DeviceRequest(count=-1, capabilities=[['gpu']])]

            # Container Control Plane URL resolution
            c_server_url = self.server_url
            if "localhost" in c_server_url or "127.0.0.1" in c_server_url:
                c_server_url = c_server_url.replace("localhost", "host.docker.internal").replace("127.0.0.1", "host.docker.internal")

            container_env = {
                "OPENMODAL_CONTROL_PLANE_URL": c_server_url,
                "PYTHONPATH": "/workspace"
            }

            # 4. Run Container via Docker SDK
            def _run_docker_sync():
                container = self.docker_client.containers.run(
                    image=image,
                    command=["python", "-u", "/workspace/runner.py"],
                    volumes=volume_mounts,
                    environment=container_env,
                    extra_hosts={"host.docker.internal": "host-gateway"},
                    device_requests=device_requests,
                    detach=True,
                    remove=False
                )
                return container

            container = await loop.run_in_executor(None, _run_docker_sync)

            # 3. Stream container output line-by-line
            def _stream_logs_sync():
                for chunk in container.logs(stream=True, follow=True):
                    yield chunk.decode("utf-8", errors="replace")

            log_generator = _stream_logs_sync()
            
            while True:
                line = await loop.run_in_executor(None, lambda: next(log_generator, None))
                if line is None:
                    break
                await ws.send(json.dumps({
                    "type": "LOG",
                    "task_id": task_id,
                    "data": line
                }))

            # 4. Wait for exit status
            wait_res = await loop.run_in_executor(None, container.wait)
            exit_code = wait_res.get("StatusCode", 1)

            # Cleanup container
            await loop.run_in_executor(None, container.remove)

            # 5. Report completion or failure
            result_file = os.path.join(workdir, "result.pkl")
            if exit_code == 0 and os.path.exists(result_file):
                with open(result_file, "rb") as f:
                    result_bytes = f.read()
                result_b64 = base64.b64encode(result_bytes).decode("utf-8")

                await ws.send(json.dumps({
                    "type": "TASK_COMPLETE",
                    "task_id": task_id,
                    "result_b64": result_b64
                }))
                print(f"✔ [Task Completed] {task_id[:8]}")
            else:
                await ws.send(json.dumps({
                    "type": "TASK_FAILED",
                    "task_id": task_id,
                    "error": f"Function execution exited with non-zero status code: {exit_code}"
                }))
                print(f"❌ [Task Failed] {task_id[:8]} (Exit Code {exit_code})")

        except Exception as e:
            await ws.send(json.dumps({
                "type": "TASK_FAILED",
                "task_id": task_id,
                "error": f"Worker execution error: {str(e)}"
            }))
            print(f"❌ [Task Error] {task_id[:8]}: {e}")

        finally:
            # Cleanup temporary run directory
            if os.path.exists(workdir):
                shutil.rmtree(workdir, ignore_errors=True)

def main():
    parser = argparse.ArgumentParser(description="OpenModal Worker Agent Daemon")
    parser.add_argument("--server", default="http://localhost:8080", help="Control Plane URL")
    parser.add_argument("--token", default="cluster-secret-token", help="Cluster Join Token")
    parser.add_argument("--id", default=None, help="Custom Worker ID")
    args = parser.parse_args()

    worker = OpenModalWorker(server_url=args.server, token=args.token, worker_id=args.id)
    asyncio.run(worker.run())

if __name__ == "__main__":
    main()
