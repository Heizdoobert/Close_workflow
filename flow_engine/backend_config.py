"""Packaged backend defaults and runtime overrides."""
import json
import os
from pathlib import Path

DEFAULTS: dict[str, dict[str, str]] = json.loads(Path(__file__).with_name("backend_defaults.json").read_text(encoding="utf-8"))


def backend_setting(env: str, key: str) -> str:
    return os.environ.get(env, "").strip() or DEFAULTS["models"][key]
