"""Interactive shells, sandboxes and post-failure debugging on a worker."""

from __future__ import annotations

import asyncio
import json
import os
import time

try:
    from .worker_files import _discard_container
except ImportError:
    from worker_files import _discard_container


class InteractiveSessions:
    async def _start_shell(self, ws, msg: dict):
        """Starts an interactive shell inside a container and pipes I/O directly to the control plane."""
        session_id = msg["session_id"]
        image = msg.get("image", "python:3.10-slim")
        use_gpu = msg.get("gpu", False)
        loop = asyncio.get_running_loop()

        try:
            device_requests = self._build_gpu_device_requests(use_gpu, self.specs, allocated_gpu_uuids=msg.get("allocated_gpu_uuids"))

            def _spawn_shell():
                c = self.docker_client.containers.run(
                    image=image,
                    command=["/bin/sh"],
                    stdin_open=True,
                    tty=True,
                    detach=True,
                    device_requests=device_requests,
                    labels=self._container_labels("shell"),
                )
                sock = c.attach_socket(params={"stdin": 1, "stdout": 1, "stderr": 1, "stream": 1})
                return c, sock

            container, sock = await loop.run_in_executor(None, _spawn_shell)
            self.active_shells[session_id] = {"container": container, "sock": sock}
            print(f"[Interactive Shell] Spawned session {session_id} on container {container.short_id}", flush=True)

            await ws.send(json.dumps({
                "type": "SHELL_OUTPUT",
                "session_id": session_id,
                "data": f"\r\n\033[32m[Container {container.short_id} Online]\033[0m\r\n# "
            }))
        except Exception as e:
            import traceback
            print(f"[Shell Spawn Error]: {e}", flush=True)
            traceback.print_exc()
            await ws.send(json.dumps({
                "type": "SHELL_OUTPUT",
                "session_id": session_id,
                "data": f"\r\n\033[31m[Container Spawn Failed: {e}]\033[0m\r\n"
            }))
            return

        def _read_pty():
            while session_id in self.active_shells:
                try:
                    raw_data = sock._sock.recv(1024)
                    if not raw_data:
                        break
                    fut = asyncio.run_coroutine_threadsafe(
                        ws.send(json.dumps({
                            "type": "SHELL_OUTPUT",
                            "session_id": session_id,
                            "data": raw_data.decode("utf-8", errors="replace")
                        })),
                        loop
                    )
                    fut.result(timeout=5)
                except Exception as e:
                    print(f"[Shell PTY Read Error]: {e}")
                    break

            # Shell closed
            _discard_container(container)
            self.active_shells.pop(session_id, None)

        import threading
        t = threading.Thread(target=_read_pty, daemon=True)
        t.start()

    async def _create_sandbox(self, ws, msg: dict):
        req_id = msg.get("request_id")
        sandbox_id = msg.get("sandbox_id")
        image = msg.get("image", "python:3.10-slim")
        runtime = msg.get("runtime", "docker")
        allow_network = msg.get("allow_network", runtime == "docker")
        extra_run_kwargs = self._build_resource_kwargs(msg.get("cpu"), msg.get("memory"), allow_network=allow_network)
        loop = asyncio.get_running_loop()

        def _boot():
            self._require_limit_support(msg.get("cpu"), msg.get("memory"))
            if runtime not in self._sandbox_runtimes():
                raise RuntimeError(f"Sandbox runtime {runtime!r} is unavailable; no fallback is permitted")
            if runtime == "gvisor":
                if allow_network:
                    raise RuntimeError("gVisor sandbox preview requires network isolation")
                extra_run_kwargs.update(runtime="runsc", network_mode="none", cap_drop=["ALL"], user="65534:65534")
            try:
                self.docker_client.images.get(image)
            except Exception:
                try:
                    self.docker_client.images.pull(image)
                except Exception as pull_error:
                    print(f"[Worker] Could not pull sandbox image {image}: {pull_error}")
            container = self.docker_client.containers.run(
                image=image,
                command=["tail", "-f", "/dev/null"],
                detach=True,
                remove=False,
                name=f"om-sb-{sandbox_id}",
                labels=self._container_labels("sandbox"),
                **extra_run_kwargs
            )
            if runtime == "gvisor":
                try:
                    container.reload()
                    if container.attrs.get("HostConfig", {}).get("Runtime") != "runsc":
                        raise RuntimeError("Docker did not confirm the requested runsc runtime")
                except Exception:
                    container.remove(force=True)
                    raise
            return container

        try:
            container = await loop.run_in_executor(None, _boot)
            ttl_s = float(msg.get("timeout", 600) or 600)
            self.active_sandboxes[sandbox_id] = {
                "container": container,
                "expires_at": (time.time() + ttl_s) if ttl_s > 0 else None,
                "timeout": ttl_s,
            }
            await ws.send(json.dumps({
                "type": "SANDBOX_RESPONSE",
                "request_id": req_id,
                "status": "CREATED",
                "runtime": runtime,
                "sandbox_id": sandbox_id
            }))
            print(f"[Sandbox Created] {sandbox_id[:8]} ({image}, ttl={int(ttl_s)}s)")
        except Exception as e:
            self._refresh_docker_if_needed(e)
            try:
                await ws.send(json.dumps({
                    "type": "SANDBOX_RESPONSE",
                    "request_id": req_id,
                    "status": "ERROR",
                    "error": str(e)
                }))
            except Exception:
                pass

    async def _exec_sandbox(self, ws, msg: dict):
        req_id = msg.get("request_id")
        sandbox_id = msg.get("sandbox_id")
        cmd = msg.get("command")
        workdir = msg.get("workdir")
        loop = asyncio.get_running_loop()

        entry = self.active_sandboxes.get(sandbox_id)
        container = entry.get("container") if isinstance(entry, dict) else entry
        expires_at = entry.get("expires_at") if isinstance(entry, dict) else None
        if expires_at and time.time() >= expires_at:
            self.active_sandboxes.pop(sandbox_id, None)
            if container is not None:
                _discard_container(container)
            container = None

        if not container:
            await ws.send(json.dumps({
                "type": "SANDBOX_RESPONSE",
                "request_id": req_id,
                "status": "ERROR",
                "error": f"Sandbox {sandbox_id} not found or expired on this worker"
            }))
            return

        def _do_exec():
            res = container.exec_run(cmd, stdout=True, stderr=True, demux=True, workdir=workdir)
            out_b, err_b = res.output
            stdout_str = out_b.decode("utf-8", errors="replace") if out_b else ""
            stderr_str = err_b.decode("utf-8", errors="replace") if err_b else ""
            return res.exit_code, stdout_str, stderr_str

        try:
            exit_code, stdout_str, stderr_str = await loop.run_in_executor(None, _do_exec)
            await ws.send(json.dumps({
                "type": "SANDBOX_RESPONSE",
                "request_id": req_id,
                "status": "COMPLETED",
                "exit_code": exit_code,
                "stdout": stdout_str,
                "stderr": stderr_str
            }))
        except Exception as e:
            await ws.send(json.dumps({
                "type": "SANDBOX_RESPONSE",
                "request_id": req_id,
                "status": "ERROR",
                "error": str(e)
            }))

    async def _terminate_sandbox(self, ws, msg: dict):
        req_id = msg.get("request_id")
        sandbox_id = msg.get("sandbox_id")
        entry = self.active_sandboxes.pop(sandbox_id, None)
        container = entry.get("container") if isinstance(entry, dict) else entry
        if container:
            if _discard_container(container):
                print(f"[Sandbox Terminated] {sandbox_id[:8]}")
        await ws.send(json.dumps({
            "type": "SANDBOX_RESPONSE",
            "request_id": req_id,
            "status": "TERMINATED",
            "sandbox_id": sandbox_id
        }))

    async def _debug_eval(self, ws, msg: dict):
        req_id = msg.get("request_id")
        task_id = msg.get("task_id")
        expr = msg.get("expression", "")
        entry = self.held_debug_sessions.get(task_id)
        if not entry or not os.path.exists(os.path.join(entry["workdir"], "debug_locals.pkl")):
            await ws.send(json.dumps({
                "type": "DEBUG_RESPONSE",
                "request_id": req_id,
                "status": "ERROR",
                "error": "No held debug workspace found on worker",
            }))
            return

        eval_script = (
            "import sys\n"
            "sys.path.insert(0, '/workspace')\n"
            "import cloudpickle\n"
            "data = cloudpickle.load(open('/workspace/debug_locals.pkl', 'rb'))\n"
            "ns = data.get('locals', {})\n"
            "val = eval(sys.argv[1], {'__builtins__': __builtins__}, ns)\n"
            "print(repr(val))\n"
        )
        loop = asyncio.get_running_loop()

        def _run_eval():
            out = self.docker_client.containers.run(
                image=entry["image"],
                command=["python", "-c", eval_script, expr],
                volumes={entry["workdir"]: {"bind": "/workspace", "mode": "ro"}},
                labels=self._container_labels("debug"),
                remove=True,
                stdout=True,
                stderr=True,
            )
            return out.decode("utf-8", errors="replace").strip()

        try:
            res_str = await loop.run_in_executor(None, _run_eval)
            await ws.send(json.dumps({
                "type": "DEBUG_RESPONSE",
                "request_id": req_id,
                "status": "OK",
                "source": "worker_container",
                "result": res_str,
            }))
        except Exception as e:
            await ws.send(json.dumps({
                "type": "DEBUG_RESPONSE",
                "request_id": req_id,
                "status": "ERROR",
                "error": str(e),
            }))
