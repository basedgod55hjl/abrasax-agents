"""
Lightweight **agent message bus** for ABRASAX: append-only JSONL + optional in-memory backend for tests.

- File (default): ``runtime/agent_bus.jsonl`` under ``ABRASAX_ROOT``
- Every ``cursor_bridge.append_action`` row is mirrored here (topic ``orchestrator``) when
  ``ABRASAX_AGENT_BUS_MIRROR=1`` (default).

Env:

- ``ABRASAX_AGENT_BUS_PATH`` — override JSONL path
- ``ABRASAX_AGENT_BUS_BACKEND`` — ``memory`` for unit tests (no disk)
- ``ABRASAX_AGENT_BUS_MIRROR`` — ``0`` to stop mirroring from ``append_action``
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_memory: List[Dict[str, Any]] = []

#: How much of the file's end ``tail()`` reads first. Grown 4x per attempt
#: until the window holds ``max_lines`` whole lines or reaches byte 0.
#: 64 KiB: one syscall covers a fresh bus file completely (no seek penalty —
#: at 4 KiB the small-file case measured 21% *slower* than a whole-file read),
#: and it still holds the last ~170 records of a typical 370 B envelope.
TAIL_CHUNK_BYTES = 1 << 16


def reset_memory_backend() -> None:
    """Clear in-memory bus (tests only)."""
    _memory.clear()


def read_memory_backend() -> List[Dict[str, Any]]:
    return list(_memory)


def bus_path() -> Path:
    root = Path(os.environ.get("ABRASAX_ROOT", Path(__file__).resolve().parents[3]))
    override = os.environ.get("ABRASAX_AGENT_BUS_PATH", "").strip()
    if override:
        p = Path(override)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    d = root / "runtime"
    d.mkdir(parents=True, exist_ok=True)
    return d / "agent_bus.jsonl"


def _use_memory() -> bool:
    return os.environ.get("ABRASAX_AGENT_BUS_BACKEND", "").strip().lower() == "memory"


def publish(
    topic: str,
    kind: str,
    data: Dict[str, Any],
    *,
    source: str = "agent",
) -> None:
    """Append one envelope to the bus."""
    env = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "topic": topic,
        "kind": kind,
        "source": source,
        "data": data,
    }
    if _use_memory():
        _memory.append(env)
        return
    p = bus_path()
    try:
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(env, ensure_ascii=False) + "\n")
    except OSError:
        pass


def publish_cursor_mirror(row: Dict[str, Any]) -> None:
    """Called from ``cursor_bridge.append_action`` for orchestrator visibility."""
    if os.environ.get("ABRASAX_AGENT_BUS_MIRROR", "1").strip().lower() in (
        "0",
        "false",
        "no",
        "off",
    ):
        return
    kind = str(row.get("type", "action"))
    publish("orchestrator", kind, row, source="cursor_bridge")


def tail(max_lines: int = 200, *, path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Read last N JSON lines from disk bus (empty if memory backend or missing file).

    Bounded read
    ------------
    The bus is append-only and never rotated, and four loops
    (``autonomous_loop``, ``loki_dev_loop``, ``pretrain_swarm_loop``,
    ``reward_loop``) call this on every cycle, so parsing the whole file to
    return 200 lines made one cycle cost grow with the log. Measured on this
    box, previous implementation vs this one, 200 lines returned, median:

        lines      file      whole-file parse    bounded read
            200   0.05 MB      1447 us            1431 us   (same path, ~0%)
          2 000   0.51 MB      2788 us            1587 us   (43%, 72% on a warm run)
         20 000   5.17 MB     19213 us            1774 us   (91%)
        200 000  51.89 MB    210803 us            1134 us   (99%)

    So above ``TAIL_CHUNK_BYTES`` the read starts at the end of the file and
    grows the window 4x until it holds ``max_lines`` whole lines or reaches the
    start; a smaller file is read whole in one call, which is what a fresh bus
    file is. The frames themselves are unchanged UTF-8 JSON lines: the bus is
    read by ``jq``, by the HUD and by every loop that predates this function,
    and a binary frame log was measured *slower* here — the codec is 2.2% of an
    append, and the reader has to parse every frame to find the last 200, while
    the format change also breaks every text consumer (`jq`, the HUD) that
    reads these lines.
    """
    if _use_memory():
        return _memory[-max_lines:]
    if max_lines <= 0:
        return []
    p = path or bus_path()
    if not p.is_file():
        return []
    try:
        size = p.stat().st_size
    except OSError:
        return []
    if size == 0:
        return []
    lines: List[str] = []
    try:
        if size <= TAIL_CHUNK_BYTES:
            # a fresh bus file fits in one read: open + read + one decode. This
            # is the path this function replaced, and on a 54 KB file the
            # seek-to-end dance measured 12% slower for identical output.
            lines = [x for x in p.read_bytes().decode("utf-8", errors="replace")
                     .splitlines() if x.strip()]
        else:
            with p.open("rb") as f:
                chunk = TAIL_CHUNK_BYTES
                while True:
                    start = max(0, size - chunk)
                    f.seek(start)
                    pieces = f.read(size - start).split(b"\n")
                    if start > 0:
                        # the window opened mid-record: this first piece is the
                        # tail of a line that began before `start`, not a record
                        pieces = pieces[1:]
                    lines = [s for s in (x.decode("utf-8", errors="replace").strip()
                                         for x in pieces) if s]
                    if start == 0 or len(lines) >= max_lines:
                        break
                    chunk *= 4
    except OSError:
        return []
    out: List[Dict[str, Any]] = []
    for line in lines[-max_lines:]:
        try:
            out.append(json.loads(line))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    return out


def format_tail_for_llm(max_lines: int = 40) -> str:
    """Compact bus tail for injection into agent / coordinator prompts."""
    rows = tail(max_lines)
    if not rows:
        return "(agent bus empty)"
    parts: List[str] = ["## Recent agent bus (newest last in file; showing tail)\n"]
    for r in rows[-max_lines:]:
        t = r.get("topic", "")
        k = r.get("kind", "")
        src = r.get("source", "")
        parts.append(f"- [{r.get('ts', '')}] {src} {t}/{k}\n")
        data = r.get("data")
        if isinstance(data, dict):
            brief = json.dumps(data, ensure_ascii=False)[:400]
            parts.append(f"  {brief}\n")
    return "".join(parts)
