import os
from typing import Optional, Dict

class Secret:
    """
    OpenModal Secret: Securely injects environment variables into remote containers.
    Supports reference to named secrets stored in the control plane, inline dictionaries,
    or local .env files.
    """
    def __init__(self, name: Optional[str] = None, env_vars: Optional[Dict[str, str]] = None):
        self.name = name
        self.env_vars = env_vars or {}

    @classmethod
    def from_name(cls, name: str) -> "Secret":
        """Reference a named secret previously created in the control plane or dashboard."""
        return cls(name=name)

    @classmethod
    def from_dict(cls, d: Dict[str, str]) -> "Secret":
        """Pass an inline dictionary of environment variables securely."""
        return cls(env_vars=d)

    @classmethod
    def from_dotenv(cls, path: str = ".env") -> "Secret":
        """Load environment variables from a local .env file."""
        env_vars = {}
        if os.path.exists(path):
            with open(path, "r") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        env_vars[k.strip()] = v.strip().strip("'\"")
        return cls(env_vars=env_vars)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "env_vars": self.env_vars
        }

