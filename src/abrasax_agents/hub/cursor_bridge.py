"""
Bridge from Python agents to the IDE — **no official Cursor “click” API exists** from repo code.

This module writes a JSONL queue the LLM (or a coordinator) can populate so *you* or a small
helper script can open files / apply edits. Optional: run `cursor` / `code` CLI if installed and
`ABRASAX_CURSOR_CLI=1`.

Safe default: only append structured records; never auto-execute shell commands from model text.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional


def actions_path() -> Path:
    root = Path(os.environ.get("ABRASAX_ROOT", Path(__file__).resolve().parents[3]))
    d = root / "runtime"
    d.mkdir(parents=True, exist_ok=True)
    return d / "cursor_agent_actions.jsonl"


def append_action(action: Dict[str, Any]) -> Path:
    """Append one JSON object (one line) for downstream tooling."""
    p = actions_path()
    row = {
        "ts": datetime.now(timezone.utc).isoformat(),
        **action,
    }
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    try:
        from .transcript_bus import publish_cursor_mirror

        publish_cursor_mirror(row)
    except Exception:
        pass
    return p


def try_open_in_ide(repo_relative_path: str) -> bool:
    """
    If ABRASAX_CURSOR_CLI=1, try `cursor` then `code` with absolute path.
    Returns True if a CLI returned 0.
    """
    if os.environ.get("ABRASAX_CURSOR_CLI", "").strip().lower() not in ("1", "true", "yes"):
        return False
    root = Path(os.environ.get("ABRASAX_ROOT", Path(__file__).resolve().parents[3]))
    target = (root / repo_relative_path).resolve()
    if not target.is_file():
        return False
    for exe in ("cursor", "code"):
        cli = shutil.which(exe)
        if not cli:
            continue
        try:
            r = subprocess.run(
                [cli, str(target)],
                capture_output=True,
                text=True,
                timeout=30,
                cwd=str(root),
            )
            if r.returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            continue
    return False
