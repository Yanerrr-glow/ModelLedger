"""Locate installed resources and writable application state."""

import os
from pathlib import Path
import sys


SOURCE_DIR = Path(__file__).resolve().parent
SOURCE_CHECKOUT = SOURCE_DIR.parent if SOURCE_DIR.name == "src" else None
UI_DIR = SOURCE_DIR / "ui"
SAMPLES_DIR = SOURCE_CHECKOUT / "数据" / "public" if SOURCE_CHECKOUT else SOURCE_DIR / "samples"


def state_directory():
    if SOURCE_CHECKOUT and not os.environ.get("MODELLEDGER_STATE_DIR"):
        return SOURCE_CHECKOUT / "temp"
    return user_state_directory()


def user_state_directory():
    """Preferences shared by the source checkout, installed app and MCP processes."""
    override = os.environ.get("MODELLEDGER_STATE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return base / "ModelLedger"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "ModelLedger"
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / "modelledger"
