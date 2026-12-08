"""The first-run setup wizard: whether it opens by itself, and the add-ons it suggests.

It opens by itself once, on a fresh install (no settings saved yet) started by run.py or the
tray app; closing or finishing it marks it done (data/setup.json). The host can open it again
from the share card at any time. Its steps use the settings, share and add-on APIs.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .config import SETTINGS_FILE

SETUP_FILE = "setup.json"

# Only add-ons that host no films themselves. Cinemeta and Public Domain Movies already ship
# with Co-Watch (addons.DEFAULT_ADDONS); this one is Stremio's own subtitle add-on.
RECOMMENDED_ADDONS = (
    {"id": "opensubtitles", "url": "https://opensubtitles-v3.strem.io/manifest.json"},
)

# What the wizard may save, on top of the saved settings (the rest stays as it is).
SETUP_KEYS = ("connection", "tailscaleExe", "osApiKey", "osUsername", "osPassword")


def load_state(data_dir: Path) -> dict:
    try:
        raw = json.loads((data_dir / SETUP_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def save_state(data_dir: Path, done: bool) -> None:
    path = data_dir / SETUP_FILE
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"done": bool(done)}), encoding="utf-8")
    os.replace(tmp, path)


def is_done(data_dir: Path) -> bool:
    """Done, or an install from before the wizard: its settings were saved without it."""
    state = load_state(data_dir)
    if "done" in state:
        return bool(state["done"])
    return (data_dir / SETTINGS_FILE).exists()


def should_open(data_dir: Path, launched: bool) -> bool:
    """By itself only in the real app: a bare uvicorn (the tests) shows it on #setup alone."""
    return launched and not is_done(data_dir)
