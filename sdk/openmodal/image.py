import hashlib
import json
import base64
import cloudpickle
from typing import List, Dict, Optional, Callable, Any

class Image:
    def __init__(
        self,
        base_image: str = "python:3.10-slim",
        pip_packages: Optional[List[str]] = None,
        apt_packages: Optional[List[str]] = None,
        commands: Optional[List[str]] = None,
        env_vars: Optional[Dict[str, str]] = None,
        build_functions: Optional[List[Dict[str, Any]]] = None
    ):
        self.base_image = base_image
        self.pip_packages = list(pip_packages) if pip_packages else []
        self.apt_packages = list(apt_packages) if apt_packages else []
        self.commands = list(commands) if commands else []
        self.env_vars = dict(env_vars) if env_vars else {}
        self.build_functions = list(build_functions) if build_functions else []

    @classmethod
    def debian_slim(cls, python_version: str = "3.10") -> "Image":
        return cls(base_image=f"python:{python_version}-slim")

    @classmethod
    def from_dockerfile(cls, path: str) -> "Image":
        """Builds an OpenModal container image directly from an existing Dockerfile on disk."""
        with open(path, "r") as f:
            content = f.read()
        digest = hashlib.sha256(content.encode()).hexdigest()[:12]
        img = cls()
        img._custom_dockerfile = content
        img._custom_tag = f"openmodal-cache:{digest}"
        return img

    def pip_install(self, *packages: str) -> "Image":
        """Add pip packages to install inside the container image."""
        new_pkgs = self.pip_packages + list(packages)
        return Image(
            base_image=self.base_image,
            pip_packages=new_pkgs,
            apt_packages=self.apt_packages,
            commands=self.commands,
            env_vars=self.env_vars,
            build_functions=self.build_functions
        )

    def apt_install(self, *packages: str) -> "Image":
        """Add system apt packages to install inside the container image."""
        new_apts = self.apt_packages + list(packages)
        return Image(
            base_image=self.base_image,
            pip_packages=self.pip_packages,
            apt_packages=new_apts,
            commands=self.commands,
            env_vars=self.env_vars,
            build_functions=self.build_functions
        )

    def run_commands(self, *commands: str) -> "Image":
        """Executes raw shell commands during the container image build."""
        new_cmds = self.commands + list(commands)
        return Image(
            base_image=self.base_image,
            pip_packages=self.pip_packages,
            apt_packages=self.apt_packages,
            commands=new_cmds,
            env_vars=self.env_vars,
            build_functions=self.build_functions
        )

    def run_function(self, fn: Callable, *args, **kwargs) -> "Image":
        """
        Executes a Python function during container image build to bake assets, model weights,
        or datasets directly into the container image layer.
        """
        pickled_b64 = base64.b64encode(cloudpickle.dumps({
            "func": fn,
            "args": args,
            "kwargs": kwargs,
            "name": getattr(fn, "__name__", "build_fn")
        })).decode("utf-8")

        new_bf = self.build_functions + [{
            "name": getattr(fn, "__name__", "build_fn"),
            "payload_b64": pickled_b64
        }]

        # Ensure cloudpickle is present in pip_packages so execution inside container succeeds
        new_pkgs = list(self.pip_packages)
        if "cloudpickle" not in new_pkgs:
            new_pkgs.append("cloudpickle")

        return Image(
            base_image=self.base_image,
            pip_packages=new_pkgs,
            apt_packages=self.apt_packages,
            commands=self.commands,
            env_vars=self.env_vars,
            build_functions=new_bf
        )

    def env(self, vars_dict: Dict[str, str]) -> "Image":
        """Add environment variables to the container image."""
        new_env = {**self.env_vars, **vars_dict}
        return Image(
            base_image=self.base_image,
            pip_packages=self.pip_packages,
            apt_packages=self.apt_packages,
            commands=self.commands,
            env_vars=new_env,
            build_functions=self.build_functions
        )

    @property
    def tag(self) -> str:
        """Deterministic image tag computed from recipe hash."""
        if hasattr(self, "_custom_tag") and self._custom_tag:
            return self._custom_tag

        if not self.pip_packages and not self.apt_packages and not self.commands and not self.env_vars and not self.build_functions:
            return self.base_image

        recipe = {
            "base": self.base_image,
            "pip": sorted(self.pip_packages),
            "apt": sorted(self.apt_packages),
            "commands": self.commands,
            "env": self.env_vars,
            "bf": [f"{bf['name']}_{bf['payload_b64'][:24]}" for bf in self.build_functions]
        }
        digest = hashlib.sha256(json.dumps(recipe, sort_keys=True).encode()).hexdigest()[:12]
        return f"openmodal-cache:{digest}"

    def to_dockerfile(self) -> str:
        """Generates the Dockerfile instructions to build this layer."""
        if hasattr(self, "_custom_dockerfile") and self._custom_dockerfile:
            return self._custom_dockerfile

        lines = [f"FROM {self.base_image}"]

        if self.apt_packages:
            pkgs = " ".join(self.apt_packages)
            lines.append(f"RUN apt-get update && apt-get install -y --no-install-recommends {pkgs} && rm -rf /var/lib/apt/lists/*")

        if self.commands:
            for cmd in self.commands:
                lines.append(f"RUN {cmd}")

        if self.pip_packages:
            pkgs = " ".join(self.pip_packages)
            lines.append(f"RUN pip install --no-cache-dir {pkgs}")

        for k, v in self.env_vars.items():
            lines.append(f"ENV {k}={v}")

        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "base_image": self.base_image,
            "tag": self.tag,
            "dockerfile": self.to_dockerfile(),
            "build_functions": self.build_functions
        }
