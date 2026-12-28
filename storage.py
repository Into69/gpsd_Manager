"""Where gpsd Manager and its converter keep their files."""

import json
import os
import platform
from pathlib import Path

IS_WINDOWS = platform.system() == "Windows"


def config_dir() -> Path:
    """Permanent folder for settings. Not the temp folder: Linux empties that at boot."""
    if IS_WINDOWS:
        base = os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming"
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "gpsd-manager"


def debug_file() -> Path:
    """The converter's latest data. Other programs read it: keep the name and place."""
    return Path(os.environ.get("TEMP", ".") if IS_WINDOWS else "/tmp") / "mcode_debug.json"


def read_json(path: Path):
    """Content of a JSON file, or None if it is missing or damaged."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_json(path: Path, data):
    """Replace a JSON file in one step, so that a power cut leaves the old or the new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)
