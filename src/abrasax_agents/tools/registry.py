"""
Summarize MCP tool descriptors (JSON in ``.../mcps/<server>/tools/*.json``) for LM Studio / dev logs.

Set ``ABRASAX_MCPS_DIR`` to your Cursor project ``mcps`` folder if not under the repo.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List


def repo_root() -> Path:
    return Path(os.environ.get("ABRASAX_ROOT", Path(__file__).resolve().parents[3]))


def discover_mcps_roots(root: Path | None = None) -> List[Path]:
    r = root or repo_root()
    env = os.environ.get("ABRASAX_MCPS_DIR", "").strip()
    if env:
        p = Path(env)
        return [p] if p.is_dir() else []
    out: List[Path] = []
    for rel in ("mcp", "mcps", Path(".cursor") / "mcps"):
        p = r / rel
        if p.is_dir():
            out.append(p)
    return out


def _summarize_tool(obj: Dict[str, Any]) -> str:
    name = obj.get("name", "?")
    desc = (obj.get("description") or "").strip().replace("\n", " ")
    if len(desc) > 220:
        desc = desc[:217] + "..."
    return f"- **{name}**: {desc}"


def build_mcp_tool_catalog_text(
    *,
    max_servers: int = 12,
    max_tools_per_server: int = 35,
) -> str:
    roots = discover_mcps_roots()
    if not roots:
        return (
            "## MCP tools (none discovered)\n\n"
            "Set **ABRASAX_MCPS_DIR** to your Cursor project `mcps` path "
            "(e.g. `.cursor/projects/<project>/mcps`) and re-run bootstrap inject.\n"
        )
    lines: List[str] = ["## MCP tool catalog (Cursor)\n"]
    lines.append(
        "These run **inside Cursor**, not inside LM Studio. Use them from Cursor chat / agent; "
        "for **vision + browser**, prefer **cursor-ide-browser** (`browser_snapshot`, "
        "`take_screenshot_afterwards` on snapshot).\n"
    )
    server_dirs = sorted({p for root in roots for p in root.iterdir() if p.is_dir()})[
        :max_servers
    ]
    for sdir in server_dirs:
        tdir = sdir / "tools"
        if not tdir.is_dir():
            continue
        lines.append(f"\n### Server `{sdir.name}`\n")
        tools = sorted(tdir.glob("*.json"))[:max_tools_per_server]
        if not tools:
            lines.append("(no tool JSON files)\n")
            continue
        for tf in tools:
            try:
                obj = json.loads(tf.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(obj, dict) and obj.get("name"):
                lines.append(_summarize_tool(obj) + "\n")
    return "".join(lines)


def build_cursor_action_help() -> str:
    return """## Cursor / repo actuation (from LM Studio)

LM Studio cannot drive Cursor keys directly. Use one of:

1. **Inbox file (automated)** — append **one JSON object per line** to
   `runtime/lm_studio_inbox.jsonl`, then run (or keep running)
   `python -m agents_hub.lm_studio_inbox --daemon --interval 1`.

   Supported ops:
   - `{"op":"append_action","payload":{"type":"note","text":"your text"}}` → `cursor_agent_actions.jsonl` + agent bus
   - `{"op":"open_file","path":"agents_hub/research.py"}` → optional `cursor`/`code` CLI if `ABRASAX_CURSOR_CLI=1`
   - `{"op":"dev_log","component":"lm","message":"..."}` → dev mirror log
   - `{"op":"bus","topic":"t","kind":"k","data":{}}` → agent bus

2. **Human** — copy model output; use Cursor Composer / Agent yourself.

3. **Dev mirror** — keep `runtime/lm_studio_dev_mirror.log` open in LM Studio as a file tab to **read** agent reasoning.
"""


def build_full_catalog_for_injection() -> str:
    return build_mcp_tool_catalog_text() + "\n" + build_cursor_action_help()
