"""
Human-readable dev stream for **LM Studio / Cursor / tail -f**.

Writes plain UTF-8 text to:

  - ``runtime/lm_studio_dev_mirror.log`` — open in LM Studio as a file tab while the server runs
  - ``agents/logs/lm_studio_dev_stream.log`` — duplicate for tailing from ``agents/logs/``

There is no stable public API to inject text *inside* LM Studio’s internal dev console from Python;
this file is the supported “readable dev log” pattern.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path


def repo_root() -> Path:
    return Path(os.environ.get("ABRASAX_ROOT", Path(__file__).resolve().parents[3]))


def primary_log_path() -> Path:
    override = (
        os.environ.get("ABRASAX_DEV_STREAM_LOG", "").strip()
        or os.environ.get("ABRASAX_GATE_LM_STUDIO_MIRROR_LOG", "").strip()
    )
    if override:
        p = Path(override)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    d = repo_root() / "runtime"
    d.mkdir(parents=True, exist_ok=True)
    return d / "lm_studio_dev_mirror.log"


def secondary_log_path() -> Path:
    alt = os.environ.get("ABRASAX_GATE_AGENTS_STREAM_LOG", "").strip()
    if alt:
        p = Path(alt)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    d = repo_root() / "agents" / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d / "lm_studio_dev_stream.log"


def _ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_paths(mirror_secondary: bool):
    yield primary_log_path()
    if mirror_secondary:
        yield secondary_log_path()


def dev_log(
    component: str,
    message: str,
    *,
    also_print: bool = False,
    mirror_secondary: bool = True,
) -> None:
    """Append a tagged message. If ``message`` contains newlines, it is written under the header."""
    ts = _ts()
    if "\n" in message.rstrip("\n"):
        block = f"[{ts}] [{component}]\n{message}"
        if not block.endswith("\n"):
            block += "\n"
    else:
        block = f"[{ts}] [{component}] {message.rstrip()}\n"
    for path in _write_paths(mirror_secondary):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(block)
        except OSError:
            pass
    if also_print:
        print(block.rstrip(), flush=True)


def dev_log_block(component: str, title: str, body: str) -> None:
    sep = "=" * 72
    msg = f"{sep}\n{title}\n{sep}\n{body.rstrip()}\n{sep}\n"
    dev_log(component, msg, mirror_secondary=True)
