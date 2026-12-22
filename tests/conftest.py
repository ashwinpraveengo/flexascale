"""Use the tools scripts/windows/install_tools.ps1 installed (helm, kubectl, ...) when they are not on PATH."""

import os
from pathlib import Path

_TOOLS = Path(__file__).resolve().parents[1] / ".tools" / "bin"
if _TOOLS.is_dir():
    os.environ["PATH"] = os.environ["PATH"] + os.pathsep + str(_TOOLS)
