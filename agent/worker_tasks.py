"""Runs one task: prepares its container, streams logs and reports the result."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import shutil
import tarfile
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Optional

import docker

try:
    from .s3_sync import sync_volume_down, sync_volume_up
except ImportError:
    from s3_sync import sync_volume_down, sync_volume_up
try:
    from .worker_files import RUNNER_SCRIPT, _mount_member, _read_task_file, _write_task_file
except ImportError:
    from worker_files import RUNNER_SCRIPT, _mount_member, _read_task_file, _write_task_file


def _task_warm_key(task: dict) -> Optional[str]:
    invocation = task.get("invocation")
    # A task lease releases its GPU reservation at completion; never retain warm GPU containers.
    if task.get("gpu"):
        return None
    if not task.get("keep_warm") or task.get("mounts") or (invocation and invocation.get("mode") == "asgi_ws"):
        return None
    fields = ("app_name", "function_name", "image", "image_recipe", "volumes", "gpu", "allocated_gpu_uuids", "cpu", "memory", "ports", "sandbox")
    settings = {field: task.get(field) for field in fields}
    settings["org_id"] = task["org_id"]
    settings["env"] = {key: value for key, value in (task.get("env") or {}).items() if key != "FERELD_STORE_TOKEN"}
    return hashlib.sha256(json.dumps(settings, sort_keys=True).encode("utf-8")).hexdigest()


class TaskExecution:
    async def _prepare_task_container(self, ws, task_data: dict, loop, ctx: dict):
        """Builds custom images, syncs volumes, unpacks mounts, and obtains/boots the task container."""
        task_id = task_data["task_id"]
        image = task_data.get("image", "python:3.10-slim")
        image_recipe = task_data.get("image_recipe")
        volumes_cfg = task_data.get("volumes", {})
        use_gpu = task_data.get("gpu", False)
        pool_key = ctx["warm_key"]
        keep_warm = task_data["keep_warm"] if pool_key is not None else 0
        payload_b64 = task_data["payload_b64"]

        c_server_url = self._container_server_url()

        # 1. Custom Image Build / Cache Check
        if image_recipe and "dockerfile" in image_recipe:
            target_tag = image_recipe.get("tag", image)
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
                    "data": f"[Worker] Building custom container layer (\033[36m{target_tag}\033[0m)...\n"
                }))
                dockerfile_content = image_recipe["dockerfile"]
                build_functions = image_recipe.get("build_functions", [])

                def _build_image_sync():
                    dockerfile_io = io.BytesIO(dockerfile_content.encode("utf-8"))
                    base_build_tag = f"{target_tag}-stage1" if build_functions else target_tag
                    self.docker_client.images.build(
                        fileobj=dockerfile_io,
                        tag=base_build_tag,
                        rm=True
                    )

                    if build_functions:
                        current_tag = base_build_tag
                        for idx, bf in enumerate(build_functions):
                            bf_name = bf.get("name", "build_fn")
                            bf_payload_b64 = bf.get("payload_b64", "")
                            stage_workdir = f"/tmp/fereld_bf_{uuid.uuid4().hex[:8]}"
                            os.makedirs(stage_workdir, exist_ok=True)
                            try:
                                payload_bytes = base64.b64decode(bf_payload_b64)
                                with open(os.path.join(stage_workdir, "bf_payload.pkl"), "wb") as f:
                                    f.write(payload_bytes)

                                bf_script = """import cloudpickle, base64, sys
with open('/tmp_bf/bf_payload.pkl', 'rb') as f:
    d = cloudpickle.load(f)
fn = d['func']
args = d.get('args', ())
kwargs = d.get('kwargs', {})
fn(*args, **kwargs)
"""
                                with open(os.path.join(stage_workdir, "run_bf.py"), "w") as f:
                                    f.write(bf_script)

                                temp_c = self.docker_client.containers.run(
                                    image=current_tag,
                                    command=["python", "/tmp_bf/run_bf.py"],
                                    volumes={stage_workdir: {"bind": "/tmp_bf", "mode": "rw"}},
                                    labels=self._container_labels("build"),
                                    detach=True
                                )
                                res = temp_c.wait()
                                if res.get("StatusCode", 0) != 0:
                                    logs = temp_c.logs().decode(errors="replace")
                                    temp_c.remove(force=True)
                                    raise RuntimeError(f"Build function '{bf_name}' failed: {logs}")

                                next_tag = target_tag if idx == len(build_functions) - 1 else f"{target_tag}-stage{idx+2}"
                                temp_c.commit(repository=next_tag)
                                temp_c.remove(force=True)
                                current_tag = next_tag
                            finally:
                                shutil.rmtree(stage_workdir, ignore_errors=True)

                    return self.docker_client.images.get(target_tag)

                await loop.run_in_executor(None, _build_image_sync)
                await ws.send(json.dumps({
                    "type": "LOG",
                    "task_id": task_id,
                    "data": f"[Worker] Image built & cached locally: \033[32m{target_tag}\033[0m\n"
                }))
            image = target_tag

        # 2. Setup Persistent Volumes with S3 Sync Down
        volume_mounts = {}
        shm_host_dir = "/tmp/fereld_shm"
        os.makedirs(shm_host_dir, exist_ok=True)
        volume_mounts[shm_host_dir] = {"bind": "/tmp/fereld_shm", "mode": "rw"}

        snap_host_dir = "/tmp/fereld_snapshots"
        os.makedirs(snap_host_dir, exist_ok=True)
        volume_mounts[snap_host_dir] = {"bind": "/tmp/fereld_snapshots", "mode": "rw"}

        volume_root = Path("/tmp/fereld_volumes").resolve()
        operator_endpoint = os.getenv("FERELD_S3_ENDPOINT") or os.getenv("AWS_ENDPOINT_URL")
        operator_bucket = os.getenv("FERELD_S3_BUCKET")
        for container_path, vol_meta in volumes_cfg.items():
            name = vol_meta["name"]
            host_vol_dir = volume_root / name
            if host_vol_dir.parent != volume_root or host_vol_dir.resolve() != host_vol_dir:
                raise ValueError("Invalid worker volume path")
            if (vol_meta.get("s3_endpoint") not in (None, operator_endpoint)
                    or vol_meta.get("s3_bucket") not in (None, operator_bucket)
                    or vol_meta.get("s3_prefix") not in (None, name)):
                raise ValueError("Volume storage is configured by the worker operator")
            host_vol_dir.mkdir(parents=True, exist_ok=True)
            sync_config = {"name": name}
            await loop.run_in_executor(None, sync_volume_down, sync_config, str(host_vol_dir))
            volume_mounts[str(host_vol_dir)] = {"bind": container_path, "mode": "rw"}
            ctx.setdefault("mounted_volumes", []).append((sync_config, str(host_vol_dir)))

        # 3. Check for warm container reuse (disabled for bidirectional stdin WS sessions)
        invocation = task_data.get("invocation")
        is_asgi_ws = isinstance(invocation, dict) and invocation.get("mode") == "asgi_ws"
        is_warm_execution = False
        workdir = None
        container = None

        if keep_warm > 0 and pool_key in self.warm_pool:
            warm_entry = self.warm_pool[pool_key]
            container = warm_entry["container"]
            workdir = warm_entry["workdir"]
            # Check container health
            try:
                container.reload()
                if container.status == "running":
                    is_warm_execution = True
                    await ws.send(json.dumps({
                        "type": "LOG",
                        "task_id": task_id,
                        "data": f"[Worker] Reusing warm container for \033[33m{pool_key}\033[0m (0ms Cold Start)!\n"
                    }))
            except Exception:
                is_warm_execution = False

        if not is_warm_execution:
            # A recovered task can overlap its previous attempt on the same host.
            workspace_root = "/tmp/fereld_warm" if keep_warm > 0 else "/tmp/fereld_runs"
            workdir = os.path.join(workspace_root, uuid.uuid4().hex)
            os.makedirs(workdir, exist_ok=False)
            ctx["workdir"] = workdir
            volume_mounts[workdir] = {"bind": "/workspace", "mode": "rw"}

            # Inject cloudpickle runtime into container workspace
            import cloudpickle
            cp_src = os.path.dirname(cloudpickle.__file__)
            shutil.copytree(cp_src, os.path.join(workdir, "cloudpickle"), dirs_exist_ok=True)

            # Inject fereld SDK into container
            from importlib.util import find_spec
            sdk_src = Path(find_spec("fereld").origin).parent
            shutil.copytree(sdk_src, os.path.join(workdir, "fereld"), dirs_exist_ok=True)
        else:
            ctx["workdir"] = workdir
            ctx["container"] = container

        ctx["is_warm"] = is_warm_execution

        # Unpack local code mounts into workspace BEFORE container launch
        mounts_cfg = task_data.get("mounts", [])
        for m in mounts_cfg:
            remote_path = m.get("remote_path", "/workspace")
            tar_b64 = m.get("tar_b64")
            file_count = m.get("file_count", 0)
            if not tar_b64:
                continue

            tar_bytes = base64.b64decode(tar_b64)
            tar_io = io.BytesIO(tar_bytes)

            target = PurePosixPath(remote_path)
            if ".." in target.parts:
                raise ValueError("Local mount target must stay under the workspace")
            if target.is_relative_to("/workspace"):
                target = target.relative_to("/workspace")
            elif target.is_absolute():
                target = target.relative_to("/")
            dest_dir = Path(workdir).joinpath(*target.parts)
            dest_dir.mkdir(parents=True, exist_ok=True)
            with tarfile.open(fileobj=tar_io, mode="r:gz") as tar:
                tar.extractall(path=dest_dir, filter=_mount_member)

            await ws.send(json.dumps({
                "type": "LOG",
                "task_id": task_id,
                "data": f"[Worker Mount] Mounted {file_count} file(s) into \033[36m{remote_path}\033[0m\n"
            }))

        # Write runner and payload into workspace BEFORE container launch
        _write_task_file(os.path.join(workdir, "runner.py"), RUNNER_SCRIPT.encode())

        _write_task_file(os.path.join(workdir, "payload.pkl"), base64.b64decode(payload_b64))

        invocation_file = os.path.join(workdir, "invocation.json")
        if invocation is not None:
            _write_task_file(invocation_file, json.dumps(invocation).encode())
        elif os.path.lexists(invocation_file):
            os.remove(invocation_file)

        for old_res in ("result.pkl", "result.json"):
            old_path = os.path.join(workdir, old_res)
            if os.path.lexists(old_path):
                os.remove(old_path)

        if not is_warm_execution:
            # GPU configuration (pin to scheduler-allocated GPU UUIDs when provided)
            allocated_gpu_uuids = task_data.get("allocated_gpu_uuids") or []
            device_requests = self._build_gpu_device_requests(use_gpu, self.specs, allocated_gpu_uuids=allocated_gpu_uuids)
            if use_gpu and not device_requests:
                req_gpu_str = str(use_gpu).lower()
                if "apple" not in req_gpu_str and "mps" not in req_gpu_str:
                    raise RuntimeError("GPU requested, but host has no NVIDIA GPU passthrough (fail-closed)")

            container_env = {
                "FERELD_CONTROL_PLANE_URL": c_server_url,
                "PYTHONPATH": "/workspace"
            }
            if task_data.get("env"):
                container_env.update(task_data["env"])
            if allocated_gpu_uuids:
                container_env["CUDA_VISIBLE_DEVICES"] = ",".join(str(u) for u in allocated_gpu_uuids)
                container_env["NVIDIA_VISIBLE_DEVICES"] = container_env["CUDA_VISIBLE_DEVICES"]

            # Resource constraints (CPU & Memory)
            cpu_val = task_data.get("cpu")
            mem_val = task_data.get("memory")
            extra_run_kwargs = self._build_resource_kwargs(cpu_val, mem_val)
            await loop.run_in_executor(None, self._require_limit_support, cpu_val, mem_val)

            # Port forward mappings
            ports_val = task_data.get("ports", [])
            if ports_val:
                port_bindings = {}
                for p in ports_val:
                    port_bindings[f"{p}/tcp"] = int(p)
                extra_run_kwargs["ports"] = port_bindings

            res_tags = []
            if cpu_val:
                res_tags.append(f"CPU: {cpu_val}")
            if mem_val:
                res_tags.append(f"RAM: {mem_val}")
            if ports_val:
                for p in ports_val:
                    res_tags.append(f"Port: {p}->{p}")
            res_str = f" [{', '.join(res_tags)}]" if res_tags else ""

            # Genuine Runtime Isolation (Fail-Closed on Unsupported Runtimes)
            sandbox = (task_data.get("sandbox") or "docker").lower().strip()
            if sandbox in ("gvisor", "kata", "firecracker", "microvm"):
                available_runtimes = {}
                try:
                    info = await loop.run_in_executor(None, self.docker_client.info)
                    available_runtimes = {k.lower(): k for k in (info.get("Runtimes") or {}).keys()}
                except Exception:
                    available_runtimes = {}

                if sandbox == "gvisor":
                    if "runsc" not in available_runtimes:
                        raise RuntimeError(
                            "Isolation policy fail-closed: gVisor ('runsc') runtime was requested but is not installed on this worker."
                        )
                    extra_run_kwargs["runtime"] = available_runtimes["runsc"]
                elif sandbox == "kata":
                    kata_rt = available_runtimes.get("kata") or available_runtimes.get("kata-runtime")
                    if not kata_rt:
                        raise RuntimeError(
                            "Isolation policy fail-closed: Kata ('kata'/'kata-runtime') runtime was requested but is not installed on this worker."
                        )
                    extra_run_kwargs["runtime"] = kata_rt
                elif sandbox == "firecracker":
                    fc_rt = available_runtimes.get("firecracker")
                    if not fc_rt:
                        raise RuntimeError(
                            "Isolation policy fail-closed: Firecracker ('firecracker') runtime was requested but is not installed on this worker."
                        )
                    extra_run_kwargs["runtime"] = fc_rt
                else:
                    kata_rt = available_runtimes.get("kata") or available_runtimes.get("kata-runtime")
                    fc_rt = available_runtimes.get("firecracker")
                    if not kata_rt and not fc_rt:
                        raise RuntimeError(
                            f"Isolation policy fail-closed: '{sandbox}' isolation requires Kata Containers or Firecracker, which is not installed on this worker."
                        )
                    extra_run_kwargs["runtime"] = fc_rt or kata_rt

                extra_run_kwargs["security_opt"] = ["no-new-privileges:true"]
                extra_run_kwargs["cap_drop"] = ["ALL"]
                extra_run_kwargs["pids_limit"] = 64
                extra_run_kwargs["tmpfs"] = {"/tmp": "rw,noexec,nosuid,size=64m"}
                await ws.send(json.dumps({
                    "type": "LOG",
                    "task_id": task_id,
                    "data": f"[Isolated Runtime: {sandbox}] Enforcing hardware/kernel isolation boundary\n"
                }))
            elif sandbox in ("hardened_docker", "hardened"):
                extra_run_kwargs["security_opt"] = ["no-new-privileges:true"]
                extra_run_kwargs["cap_drop"] = ["ALL"]
                extra_run_kwargs["pids_limit"] = 64
                extra_run_kwargs["network_mode"] = "none"
                extra_run_kwargs["tmpfs"] = {"/tmp": "rw,noexec,nosuid,size=64m"}

            # Never allow untrusted workloads to mount host Docker socket or sensitive host paths
            forbidden_prefixes = ("/var/run/docker.sock", "/run/docker.sock", "/etc", "/root", "/proc", "/sys")
            for host_bind in list(volume_mounts.keys()):
                norm_bind = os.path.normpath(str(host_bind))
                if any(norm_bind == fp or norm_bind.startswith(fp + "/") for fp in forbidden_prefixes):
                    raise RuntimeError(f"Security policy blocked forbidden host mount: {host_bind}")

            await ws.send(json.dumps({
                "type": "LOG",
                "task_id": task_id,
                "data": f"[Worker] Booting container with image \033[1m{image}\033[0m{res_str}...\n"
            }))
            if ports_val:
                for p in ports_val:
                    await ws.send(json.dumps({
                        "type": "LOG",
                        "task_id": task_id,
                        "data": f"[Port Forwarded] Container port \033[36m{p}\033[0m forwarded to \033[32mhttp://localhost:{p}\033[0m\n"
                    }))

            # Start container: keep alive if keep_warm > 0, else execute runner directly
            def _create_container():
                if keep_warm > 0:
                    cmd = ["tail", "-f", "/dev/null"]
                else:
                    cmd = ["python", "-u", "/workspace/runner.py"]

                run_kwargs = dict(extra_run_kwargs)
                if is_asgi_ws:
                    run_kwargs["stdin_open"] = True

                try:
                    c = self.docker_client.containers.run(
                        image=image,
                        command=cmd,
                        volumes=volume_mounts,
                        environment=container_env,
                        extra_hosts={"host.docker.internal": "host-gateway"},
                        device_requests=device_requests,
                        detach=True,
                        remove=False,
                        labels=self._container_labels("task"),
                        **run_kwargs
                    )
                    ws_sock = c.attach_socket(params={"stdin": 1, "stream": 1}) if is_asgi_ws else None
                    return c, ws_sock
                except docker.errors.ImageNotFound as img_err:
                    raise RuntimeError(
                        f"Container image '{image}' could not be pulled or found. Verify image name and registry credentials: {img_err}"
                    ) from img_err
                except docker.errors.APIError as api_err:
                    err_text = str(api_err)
                    if device_requests and ("nvidia" in err_text.lower() or "gpu" in err_text.lower() or "device" in err_text.lower()):
                        raise RuntimeError(
                            f"Failed to attach NVIDIA GPU to container '{image}' (check nvidia-container-toolkit & Docker daemon runtime): {api_err}"
                        ) from api_err
                    raise

            container, ws_sock = await loop.run_in_executor(None, _create_container)
            ctx["container"] = container
            if ws_sock is not None and hasattr(self, "active_ws_inputs"):
                self.active_ws_inputs[task_id] = (container, ws_sock)

            if keep_warm > 0:
                self.warm_pool[pool_key] = {
                    "container": container,
                    "workdir": workdir,
                    "keep_warm": keep_warm,
                    "last_used": time.time()
                }

    async def _execute_task(self, ws, task_data: dict):
        task_id = task_data["task_id"]
        app_name = task_data.get("app_name", "default")
        function_name = task_data.get("function_name", "default")
        pool_key = None
        keep_warm = 0
        acquired_warm_lock = None

        loop = asyncio.get_running_loop()
        c_server_url = self._container_server_url()
        container = None
        workdir = None
        is_warm_execution = False
        held_for_debug = False
        ctx = {"container": None, "workdir": None, "is_warm": False}
        self.active_tasks[task_id] = None
        self._report_socket = ws
        if task_data.get("attempt_id") and task_data.get("fencing_token") is not None:
            self._attempts[task_id] = (task_data["attempt_id"], task_data["fencing_token"])

        try:
            pool_key = _task_warm_key(task_data)
            if pool_key is not None:
                lock = self._warm_locks.setdefault(pool_key, asyncio.Lock())
                await lock.acquire()
                acquired_warm_lock = lock
                keep_warm = task_data["keep_warm"]
            print(f"\n[Task Received] {task_id[:8]} ({app_name}/{function_name}) [keep_warm={keep_warm}s]")
            ctx["warm_key"] = pool_key
            await self._prepare_task_container(ws, task_data, loop, ctx)
            container = ctx["container"]
            workdir = ctx["workdir"]
            is_warm_execution = ctx["is_warm"]
            result_file = os.path.join(workdir, "result.pkl")
            result_json_file = os.path.join(workdir, "result.json")
            if container:
                self.active_tasks[task_id] = container

            if task_id in self._canceled_tasks:
                return
            # Image preparation is separate from the per-attempt execution budget.
            timeout = int(task_data.get("timeout", 300))
            deadline = loop.time() + timeout
            if is_warm_execution or keep_warm > 0:
                # Exec inside running warm container
                def _exec_stream():
                    exec_env = ["PYTHONPATH=/workspace", f"FERELD_CONTROL_PLANE_URL={c_server_url}"]
                    if task_data.get("env"):
                        for k, v in task_data["env"].items():
                            exec_env.append(f"{k}={v}")

                    exec_inst = container.client.api.exec_create(
                        container.id,
                        cmd=["python", "-u", "/workspace/runner.py"],
                        environment=exec_env
                    )
                    exec_id = exec_inst["Id"]
                    stream = container.client.api.exec_start(exec_id, stream=True)
                    buf = ""
                    for chunk in stream:
                        buf += chunk.decode("utf-8", errors="replace")
                        while "\n" in buf:
                            line, buf = buf.split("\n", 1)
                            yield line + "\n"
                    if buf:
                        yield buf

                stream_gen = _exec_stream()
            else:
                # Standard container logs
                def _stream_logs():
                    for chunk in container.logs(stream=True, follow=True):
                        yield chunk.decode("utf-8", errors="replace")

                stream_gen = _stream_logs()

            # Iterate stream lines and detect structured ASGI WS / Yield markers
            while True:
                remaining = deadline - loop.time()
                try:
                    if remaining <= 0:
                        raise asyncio.TimeoutError
                    line = await asyncio.wait_for(
                        loop.run_in_executor(None, next, stream_gen, None), timeout=remaining
                    )
                except asyncio.TimeoutError:
                    raise TimeoutError(f"Task exceeded its {timeout}s execution timeout") from None
                if line is None:
                    break

                if "__OM_ASGI_WS__" in line and "__OM_END__" in line:
                    start_idx = line.find("__OM_ASGI_WS__") + len("__OM_ASGI_WS__")
                    end_idx = line.find("__OM_END__", start_idx)
                    if end_idx != -1:
                        try:
                            ev = json.loads(line[start_idx:end_idx])
                            await ws.send(json.dumps({
                                "type": "ASGI_WS_EVENT",
                                "task_id": task_id,
                                "event": ev,
                            }))
                        except Exception:
                            pass
                elif "__OM_YIELD__" in line and "__OM_END__" in line:
                    start_idx = line.find("__OM_YIELD__") + len("__OM_YIELD__")
                    end_idx = line.find("__OM_END__", start_idx)
                    raw_section = line[start_idx:end_idx] if end_idx != -1 else line[start_idx:]
                    data_json_val = None
                    if "__OM_YIELD_JSON__" in raw_section:
                        yield_b64, json_b64 = raw_section.split("__OM_YIELD_JSON__", 1)
                        try:
                            data_json_val = json.loads(base64.b64decode(json_b64).decode("utf-8"))
                        except Exception:
                            data_json_val = None
                    else:
                        yield_b64 = raw_section
                    yield_payload = {
                        "type": "YIELD",
                        "task_id": task_id,
                        "data_b64": yield_b64,
                    }
                    if task_data.get("attempt_id") is not None:
                        yield_payload["attempt_id"] = task_data.get("attempt_id")
                    if task_data.get("fencing_token") is not None:
                        yield_payload["fencing_token"] = task_data.get("fencing_token")
                    if data_json_val is not None:
                        yield_payload["data_json"] = data_json_val
                    await self._send_report(yield_payload)
                else:
                    log_payload = {
                        "type": "LOG",
                        "task_id": task_id,
                        "data": line
                    }
                    if task_data.get("attempt_id") is not None:
                        log_payload["attempt_id"] = task_data.get("attempt_id")
                    if task_data.get("fencing_token") is not None:
                        log_payload["fencing_token"] = task_data.get("fencing_token")
                    await self._send_report(log_payload)

            # Check completion result (with retry for host filesystem flush on macOS Docker VirtioFS)
            result_found = False
            for _ in range(25):
                if os.path.lexists(result_file) and os.lstat(result_file).st_size > 0:
                    result_found = True
                    break
                await asyncio.sleep(0.04)

            if result_found:
                # Required cloud volume writes must succeed before acknowledging
                # a successful result. This is not a cross-file transaction.
                if task_id in getattr(self, "_canceled_tasks", set()):
                    return
                for sync_config, host_vol_dir in ctx.get("mounted_volumes", []):
                    await loop.run_in_executor(None, sync_volume_up, sync_config, host_vol_dir)
                if task_id in getattr(self, "_canceled_tasks", set()):
                    return
                result_b64 = base64.b64encode(_read_task_file(result_file) or b"").decode("utf-8")
                result_json = _read_task_file(result_json_file)
                result_json_str = result_json.decode("utf-8", errors="replace") if result_json else None

                complete_msg = {
                    "type": "TASK_COMPLETE",
                    "task_id": task_id,
                    "result_b64": result_b64
                }
                if task_data.get("attempt_id") is not None:
                    complete_msg["attempt_id"] = task_data.get("attempt_id")
                if task_data.get("fencing_token") is not None:
                    complete_msg["fencing_token"] = task_data.get("fencing_token")
                if result_json_str is not None:
                    complete_msg["result_json"] = result_json_str
                await self._send_report(complete_msg, terminal=True)
                print(f"[Task Completed] {task_id[:8]}")

                if keep_warm > 0 and pool_key in self.warm_pool:
                    self.warm_pool[pool_key]["last_used"] = time.time()
            elif task_id in getattr(self, "_canceled_tasks", set()):
                print(f"[Task Canceled Cleanly] {task_id[:8]}")
            else:
                dbg_ctx = None
                err_msg = "Execution exited without writing result.pkl"
                debug_file = os.path.join(workdir, "debug_context.json") if workdir else None
                debug_bytes = _read_task_file(debug_file) if debug_file else None
                if debug_bytes:
                    try:
                        dbg_ctx = json.loads(debug_bytes)
                        exc_t = dbg_ctx.get("exception_type")
                        exc_m = dbg_ctx.get("exception_message")
                        if exc_t:
                            err_msg = f"{exc_t}: {exc_m}"
                    except Exception:
                        dbg_ctx = None

                hold_sec = float((task_data.get("env") or {}).get("FERELD_DEBUG_HOLD_SECONDS", 0) or 0)
                if hold_sec > 0 and dbg_ctx is not None and workdir:
                    held_for_debug = True
                    self.held_debug_sessions[task_id] = {
                        "workdir": workdir,
                        "image": task_data.get("image", "python:3.10-slim"),
                        "expires_at": time.time() + min(hold_sec, 600.0),
                    }
                    dbg_ctx["held_for_eval"] = True

                fail_payload = {
                    "type": "TASK_FAILED",
                    "task_id": task_id,
                    "error": err_msg,
                }
                if task_data.get("attempt_id") is not None:
                    fail_payload["attempt_id"] = task_data.get("attempt_id")
                if task_data.get("fencing_token") is not None:
                    fail_payload["fencing_token"] = task_data.get("fencing_token")
                if dbg_ctx is not None:
                    fail_payload["debug_context"] = dbg_ctx

                await self._send_report(fail_payload, terminal=True)
                print(f"[Task Failed] {task_id[:8]} ({err_msg})")

        except Exception as e:
            self._refresh_docker_if_needed(e)
            container = ctx.get("container") or container
            workdir = ctx.get("workdir") or workdir
            # An interrupted execution must never be reused for another invocation.
            if container is not None:
                keep_warm = 0
                if task_id in self._canceled_tasks:
                    return
            try:
                err_payload = {
                    "type": "TASK_FAILED",
                    "task_id": task_id,
                    "error": f"Worker execution error: {str(e)}"
                }
                if task_data.get("attempt_id") is not None:
                    err_payload["attempt_id"] = task_data.get("attempt_id")
                if task_data.get("fencing_token") is not None:
                    err_payload["fencing_token"] = task_data.get("fencing_token")
                await self._send_report(err_payload, terminal=True)
            except Exception as send_err:
                print(f"[Worker] Could not send TASK_FAILED for {task_id[:8]}: {send_err}")
            print(f"[Task Error] {task_id[:8]}: {e}")

        finally:
            try:
                self.active_tasks.pop(task_id, None)
                if task_data.get("attempt_id"):
                    self._attempts.pop(task_id, None)
                if hasattr(self, "active_ws_inputs"):
                    ws_in = self.active_ws_inputs.pop(task_id, None)
                    if ws_in:
                        try:
                            if isinstance(ws_in, tuple):
                                _, s_close = ws_in
                                if s_close:
                                    s_close.close()
                            elif hasattr(ws_in, "close"):
                                ws_in.close()
                        except Exception:
                            pass
                if hasattr(self, "_canceled_tasks") and task_id in self._canceled_tasks:
                    self._canceled_tasks.discard(task_id)
                    keep_warm = 0
                container = ctx.get("container") or container
                workdir = ctx.get("workdir") or workdir

                # If not keep-warm, cleanup container and workspace immediately (unless held for debug eval)
                if keep_warm <= 0:
                    if container:
                        if pool_key is not None and self.warm_pool.get(pool_key, {}).get("container") is container:
                            self.warm_pool.pop(pool_key)
                        try:
                            await loop.run_in_executor(None, lambda: container.remove(force=True))
                        except docker.errors.NotFound:
                            pass
                        except Exception as cleanup_error:
                            print(f"[Worker] Could not remove container for {task_id[:8]}: {cleanup_error}")
                    if not held_for_debug and workdir and os.path.exists(workdir):
                        shutil.rmtree(workdir, ignore_errors=True)
            finally:
                if acquired_warm_lock is not None:
                    acquired_warm_lock.release()
