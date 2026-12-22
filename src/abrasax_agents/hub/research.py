"""Hook 15_LLM_PRETRAIN autoresearch loop (train+compress, one shot)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
PRETRAIN = REPO / "15_LLM_PRETRAIN" / "autoresearch_loop.py"
# Windows absolute path (same checkout): C:\Windows\System32\abrasax\15_LLM_PRETRAIN\autoresearch_loop.py


def run_autoresearch_once(note: str = "agents_hub") -> int:
    """Run `autoresearch_loop.py --once`. Returns process return code."""
    if not PRETRAIN.is_file():
        return -1
    env = os.environ.copy()
    env.setdefault("ABRASAX_TIME_BUDGET", env.get("AUTORESEARCH_BUDGET", "300"))
    p = subprocess.run(
        [sys.executable, str(PRETRAIN), "--once", "--note", note],
        cwd=str(PRETRAIN.parent),
        env=env,
    )
    return p.returncode


def maybe_autoresearch_on_boot() -> None:
    if os.environ.get("ABRASAX_AUTORESEARCH_ON_BOOT", "").strip().lower() not in (
        "1",
        "true",
        "yes",
    ):
        return
    run_autoresearch_once("boot")
