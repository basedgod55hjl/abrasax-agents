"""agents_hub.config_gateways — apply config/gateways.json paths to the environment."""
from __future__ import annotations

import json
import os
from pathlib import Path

try:  # ABRASAX_JEV
    from abrasax_jev import decide as jev_decide, yesno as jev_yesno  # noqa: F401
except Exception:
    jev_decide = jev_yesno = None

_GATE_MAP = {
    "clawdbot": ("ABRASAX_GATE_CLAWDBOT", ("repo_path", "path")),
    "agent_zero": ("ABRASAX_GATE_AGENT_ZERO", ("vendor_path", "path")),
}


def apply_gateway_paths_to_environ(root) -> dict:
    """Read config/gateways.json and export the known gateway paths."""
    root = Path(root)
    gate_file = root / "config" / "gateways.json"
    try:
        data = json.loads(gate_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    applied: dict = {}
    for key, (env_name, fields) in _GATE_MAP.items():
        section = data.get(key) or {}
        for field in fields:
            value = section.get(field)
            if value:
                os.environ[env_name] = str(value)
                applied[key] = str(value)
                break
    return applied
