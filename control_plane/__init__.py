"""Fereld control plane."""
import os

# Accept the old OPENMODAL_* variable names; FERELD_* wins when both are set.
for _k, _v in list(os.environ.items()):
    if _k.startswith("OPENMODAL_"):
        os.environ.setdefault("FERELD_" + _k[len("OPENMODAL_"):], _v)
