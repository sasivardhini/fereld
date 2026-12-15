"""Helpers that keep setups made under the old name (OpenModal) working."""
import os
from pathlib import Path


def apply_legacy_env() -> None:
    """Copy OPENMODAL_* variables to FERELD_* unless FERELD_* is already set."""
    for key, value in list(os.environ.items()):
        if key.startswith("OPENMODAL_"):
            os.environ.setdefault("FERELD_" + key[len("OPENMODAL_"):], value)


def home_dir() -> Path:
    """~/.fereld, or ~/.openmodal if only the old directory exists."""
    new = Path.home() / ".fereld"
    old = Path.home() / ".openmodal"
    if not new.exists() and old.exists():
        return old
    return new
