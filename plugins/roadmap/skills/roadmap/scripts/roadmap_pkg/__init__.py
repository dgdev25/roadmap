"""Zero-dependency stdlib modules for the /roadmap skill."""

from __future__ import annotations

import os
import sys
from pathlib import Path

if sys.platform == "win32":
    os.environ.setdefault("NoDefaultCurrentDirectoryInExePath", "1")

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
ROADMAP_SCRIPT = SCRIPTS_DIR / "roadmap.py"
SKILL_ROOT = SCRIPTS_DIR.parent


def resolve_override(name: str, default):
    """Allow tests patching the top-level roadmap module to intercept internal calls seamlessly."""
    for mod_name in ("roadmap_mod", "roadmap", "__main__"):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, name):
            fn = getattr(mod, name)
            if fn is not default:
                return fn
    return default
