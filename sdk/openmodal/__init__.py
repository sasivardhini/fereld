"""Old name of the ``fereld`` package.

``import openmodal`` and ``from openmodal.function import ...`` keep working and
give you the same modules as ``fereld``. New code should import ``fereld``.
"""
import importlib
import pkgutil
import sys
import warnings

import fereld

warnings.warn(
    "The 'openmodal' package was renamed to 'fereld'; use 'import fereld' instead.",
    DeprecationWarning,
    stacklevel=2,
)

for _info in pkgutil.iter_modules(fereld.__path__):
    if not _info.name.startswith("_"):
        sys.modules[f"{__name__}.{_info.name}"] = importlib.import_module(f"fereld.{_info.name}")

sys.modules[__name__] = fereld
