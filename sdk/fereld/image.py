import hashlib
import json
import base64
import re
import shlex
import sys
import cloudpickle
from typing import List, Dict, Optional, Callable, Any, Tuple, Union

LOCAL_PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"
# Functions travel as pickled bytecode, which only the same Python minor version can read.
DEFAULT_IMAGE = f"python:{LOCAL_PYTHON}-slim"

# A build step is (kind, payload). Steps are rendered into the Dockerfile in the
# order they were added, so `.pip_install("x").run_commands("python -c 'import x'")`
# installs x before the command runs.
Step = Tuple[str, Any]


class Image:
    def __init__(
        self,
        base_image: str = DEFAULT_IMAGE,
        pip_packages: Optional[List[str]] = None,
        apt_packages: Optional[List[str]] = None,
        commands: Optional[List[str]] = None,
        env_vars: Optional[Dict[str, str]] = None,
        build_functions: Optional[List[Dict[str, Any]]] = None,
        steps: Optional[List[Step]] = None,
    ):
        self.base_image = base_image
        self.build_functions = list(build_functions) if build_functions else []
        if steps is not None:
            self.steps: List[Step] = list(steps)
        else:
            # Constructor arguments have no call order; use the conventional one.
            self.steps = []
            if apt_packages:
                self.steps.append(("apt", list(apt_packages)))
            if pip_packages:
                self.steps.append(("pip", list(pip_packages)))
            for cmd in commands or []:
                self.steps.append(("run", cmd))
            if env_vars:
                self.steps.append(("env", dict(env_vars)))

    # Read-only views kept for callers that inspect the recipe.
    @property
    def pip_packages(self) -> List[str]:
        return [p for kind, val in self.steps if kind == "pip" for p in val]

    @property
    def apt_packages(self) -> List[str]:
        return [p for kind, val in self.steps if kind == "apt" for p in val]

    @property
    def commands(self) -> List[str]:
        return [val for kind, val in self.steps if kind == "run"]

    @property
    def env_vars(self) -> Dict[str, str]:
        merged: Dict[str, str] = {}
        for kind, val in self.steps:
            if kind == "env":
                merged.update(val)
        return merged

    def _with(self, step: Optional[Step] = None, build_functions=None) -> "Image":
        return Image(
            base_image=self.base_image,
            build_functions=self.build_functions if build_functions is None else build_functions,
            steps=self.steps + ([step] if step else []),
        )

    @classmethod
    def debian_slim(cls, python_version: str = LOCAL_PYTHON) -> "Image":
        return cls(base_image=f"python:{python_version}-slim")

    @classmethod
    def from_dockerfile(cls, path: str) -> "Image":
        """Builds a Fereld container image directly from an existing Dockerfile on disk."""
        with open(path, "r") as f:
            content = f.read()
        digest = hashlib.sha256(content.encode()).hexdigest()[:12]
        img = cls()
        img._custom_dockerfile = content
        img._custom_tag = f"fereld-cache:{digest}"
        return img

    def pip_install(self, *packages: str) -> "Image":
        """Add pip packages to install inside the container image."""
        return self._with(("pip", list(packages)) if packages else None)

    def apt_install(self, *packages: str) -> "Image":
        """Add system apt packages to install inside the container image."""
        return self._with(("apt", list(packages)) if packages else None)

    def run_commands(self, *commands: str) -> "Image":
        """Executes raw shell commands during the image build, after every earlier step."""
        img = self._with()
        for cmd in commands:
            img = img._with(("run", cmd))
        return img

    def run_function(self, fn: Callable, *args, **kwargs) -> "Image":
        """
        Executes a Python function during container image build to bake assets, model weights,
        or datasets directly into the container image layer. Build functions run after all
        Dockerfile steps.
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

        img = self
        if "cloudpickle" not in self.pip_packages:
            img = self._with(("pip", ["cloudpickle"]))
        return img._with(build_functions=new_bf)

    def env(self, vars_dict: Dict[str, str]) -> "Image":
        """Set environment variables; later steps see them."""
        return self._with(("env", dict(vars_dict)) if vars_dict else None)

    @property
    def tag(self) -> str:
        """Deterministic image tag computed from recipe hash."""
        if hasattr(self, "_custom_tag") and self._custom_tag:
            return self._custom_tag

        if not self.steps and not self.build_functions:
            return self.base_image

        recipe = {
            "base": self.base_image,
            "steps": [[kind, val] for kind, val in self.steps],
            "bf": [f"{bf['name']}_{bf['payload_b64'][:24]}" for bf in self.build_functions]
        }
        digest = hashlib.sha256(json.dumps(recipe, sort_keys=True).encode()).hexdigest()[:12]
        return f"fereld-cache:{digest}"

    def to_dockerfile(self) -> str:
        """Generates the Dockerfile instructions, one block per step, in the order added."""
        if hasattr(self, "_custom_dockerfile") and self._custom_dockerfile:
            return self._custom_dockerfile

        lines = [f"FROM {self.base_image}"]
        for kind, val in self.steps:
            if kind == "apt":
                pkgs = " ".join(shlex.quote(p) for p in val)
                lines.append(f"RUN apt-get update && apt-get install -y --no-install-recommends {pkgs} && rm -rf /var/lib/apt/lists/*")
            elif kind == "pip":
                pkgs = " ".join(shlex.quote(p) for p in val)
                lines.append(f"RUN pip install --no-cache-dir {pkgs}")
            elif kind == "run":
                lines.append(f"RUN {val}")
            elif kind == "env":
                for k, v in val.items():
                    lines.append(f"ENV {k}={json.dumps(str(v))}")
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "base_image": self.base_image,
            "tag": self.tag,
            "dockerfile": self.to_dockerfile(),
            "build_functions": self.build_functions
        }


def python_mismatch(image: Union[str, Image]) -> Optional[str]:
    """Explain why an official Python image cannot read functions sent from this interpreter, or return None."""
    base = image.base_image if isinstance(image, Image) else str(image)
    if isinstance(image, Image) and getattr(image, "_custom_dockerfile", None):
        return None
    found = re.match(r"(?:docker\.io/)?(?:library/)?python:(\d+\.\d+)", base)
    if not found or found[1] == LOCAL_PYTHON:
        return None
    return (f"The image {base} has Python {found[1]}, but this function is sent from Python {LOCAL_PYTHON}, so it will probably "
            f"fail. Leave out image= to match automatically, or use python:{LOCAL_PYTHON}-slim.")
