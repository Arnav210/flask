"""Every filesystem location Jarvis uses, in one place.

Two roots, because the code and the data it produces no longer share a folder:

  CODE_ROOT     this repository (where model/jarvis/, scripts/jarvis/ and model/dataconfigs/jarvis/ live)
  JARVIS_HOME   where Jarvis keeps what it makes and reads at run time (captures, masks, logs, music library,
                briefing). Defaults to ~/Jarvis, where an existing install already has them, so the merge does not
                orphan old data. Set JARVIS_HOME in .env or the environment to put it elsewhere.

Every location below can also be overridden on its own with the variable named beside it. The Flask app loads .env
(see __init__.py), so a JARVIS_* line there reaches this module. Nothing here creates or touches a directory.
"""
import os
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parents[2]


def _path(variable, default):
    value = os.environ.get(variable)
    return Path(value).expanduser() if value else Path(default)


JARVIS_HOME = _path("JARVIS_HOME", Path.home() / "Jarvis")

# Data Jarvis writes or reads at run time
FOOTAGE_DIR = _path("JARVIS_FOOTAGE_DIR", JARVIS_HOME / "Footage")
MASKS_DIR = _path("JARVIS_MASKS_DIR", JARVIS_HOME / "Masks")
RUNS_DIR = _path("JARVIS_RUNS_DIR", MASKS_DIR / "runs")
MONITOR_DIR = _path("JARVIS_MONITOR_DIR", JARVIS_HOME / "object_monitor" / "object_monitor")
DATA_DIR = _path("JARVIS_DATA_DIR", JARVIS_HOME / "data")
MODELS_DIR = _path("JARVIS_MODELS_DIR", JARVIS_HOME / "models")

# Code that ships with this repo
SAM3_SOURCE = CODE_ROOT / "model" / "jarvis" / "vision" / "sam3_process.py"
