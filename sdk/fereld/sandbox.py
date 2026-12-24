import json
import logging
import urllib.request
import urllib.error
from typing import Optional, Any
from .config import config

log = logging.getLogger("fereld.sandbox")

class StreamBuffer:
    def __init__(self, content: str = ""):
        self._content = content

    def read(self) -> str:
        return self._content

    def __str__(self) -> str:
        return self._content

class SandboxProcess:
    def __init__(self, exit_code: int, stdout: str, stderr: str):
        self.returncode = exit_code
        self.stdout = StreamBuffer(stdout)
        self.stderr = StreamBuffer(stderr)

    def wait(self) -> int:
        return self.returncode

    def poll(self) -> Optional[int]:
        return self.returncode

class Sandbox:
    def __init__(self, sandbox_id: str, app_name: str = "default-app", image: str = "python:3.10-slim"):
        self.sandbox_id = sandbox_id
        self.app_name = app_name
        self.image = image
        self._terminated = False

    @classmethod
    def create(
        cls,
        image: str = "python:3.10-slim",
        app: Optional[Any] = None,
        timeout: int = 600,
        cpu: float = 1.0,
        memory: str = "2GiB",
        allow_network: Optional[bool] = None,
        runtime: str = "docker",
    ) -> "Sandbox":
        """
        Programmatically creates an isolated, long-lived sandbox container on a worker node.
        Modal.com-compatible: sandbox.exec(*cmd) runs arbitrary commands with live output capture.
        """
        app_name = app.name if app else "default-app"
        url = f"{config.control_plane_url}/v1/sandboxes"
        body = json.dumps({
            "image": image,
            "app_name": app_name,
            "timeout": timeout,
            "cpu": cpu,
            "memory": memory,
            "allow_network": allow_network,
            "runtime": runtime,
        }).encode("utf-8")

        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": f"Bearer {config.api_key}",
                "Content-Type": "application/json",
                "User-Agent": "Fereld-SDK"
            },
            method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=35) as res:
                data = json.loads(res.read().decode("utf-8"))
                sb_id = data["sandbox"]["sandbox_id"]
                return cls(sandbox_id=sb_id, app_name=app_name, image=image)
        except urllib.error.HTTPError as e:
            err_msg = e.read().decode("utf-8")
            raise RuntimeError(f"Failed to create sandbox: {err_msg}")

    def exec(self, *cmd: str, workdir: Optional[str] = None) -> SandboxProcess:
        """
        Executes a command inside the active sandbox container.
        Returns a SandboxProcess with stdout.read(), stderr.read(), and wait().
        """
        if self._terminated:
            raise RuntimeError("Cannot execute commands on a terminated sandbox")

        url = f"{config.control_plane_url}/v1/sandboxes/{self.sandbox_id}/exec"
        command_list = list(cmd)
        body = json.dumps({
            "command": command_list,
            "workdir": workdir
        }).encode("utf-8")

        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": f"Bearer {config.api_key}",
                "Content-Type": "application/json",
                "User-Agent": "Fereld-SDK"
            },
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=60) as res:
            data = json.loads(res.read().decode("utf-8"))
            return SandboxProcess(
                exit_code=data.get("exit_code", 0),
                stdout=data.get("stdout", ""),
                stderr=data.get("stderr", "")
            )

    def terminate(self):
        """Terminates and destroys the sandbox container."""
        if self._terminated:
            return
        url = f"{config.control_plane_url}/v1/sandboxes/{self.sandbox_id}/terminate"
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {config.api_key}"},
            method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=10):
                self._terminated = True
        except Exception as exc:
            log.warning("Could not terminate sandbox %s; it runs until its timeout: %s", self.sandbox_id, exc)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.terminate()

