"""
Autonomous coordinator: **4 parallel processes** scan disjoint slices of the repo, log tails are
merged and sent to the local LLM with NotebookLM sidecar (via `chat_completion`). The model
returns structured actions (open file, notes, patch paths). Optional: run `15_LLM_PRETRAIN`
autoresearch once when the model asks for **training self-improvement**.

**Cursor limitation:** the LLM cannot directly drive Cursor mouse/keyboard. We record
`cursor_agent_actions.jsonl` and optionally call `cursor`/`code` CLI when `ABRASAX_CURSOR_CLI=1`.
For web UIs, use Cursor’s browser MCP manually; it is not invoked from this module.

**Agent bus:** publishes `cycle_start` / `cycle_end` / `error` to `runtime/agent_bus.jsonl` and injects a
recent bus tail into the user prompt when `ABRASAX_AUTONOMOUS_INCLUDE_BUS=1` (default).

Run once:
  python -m abrasax_agents.runtime.loop --once

Daemon (re-stream logs each cycle, no sleep if interval 0):
  python -m abrasax_agents.runtime.loop --daemon --interval 0
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Tuple

_REPO = Path(__file__).resolve().parents[3]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

try:  # env loader from the host checkout is optional
    from main_env import try_load_abrasax_env
except Exception:  # noqa: BLE001
    def try_load_abrasax_env(*_args, **_kwargs):
        return {}

from ..hub.transcript_bus import format_tail_for_llm, publish
from ..hub.cursor_bridge import append_action, try_open_in_ide
from ..hub.dev_stream_log import dev_log, dev_log_block
from ..hub.lmstudio import chat_completion
from ..hub.research import run_autoresearch_once

CODE_SUFFIX = {
    ".py",
    ".js",
    ".mjs",
    ".ts",
    ".tsx",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".cs",
    ".md",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
}

SKIP_DIR_NAMES = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    "dist",
    "build",
    "target",
    "snapshot_tmp",
    "tmp",
    ".loki",
    "mcps",
    ".cursor",
    "11_REPO_VAULT",
}


def _repo_root() -> Path:
    try_load_abrasax_env(__file__)
    return Path(os.environ.get("ABRASAX_ROOT", Path(__file__).resolve().parents[3]))


def _skip_dirs() -> set[str]:
    extra = os.environ.get("ABRASAX_AUTONOMOUS_SKIP_DIRS", "")
    s = set(SKIP_DIR_NAMES)
    for part in extra.split(","):
        p = part.strip()
        if p:
            s.add(p)
    return s


def _max_workers() -> int:
    raw = os.environ.get("ABRASAX_AUTONOMOUS_WORKERS", "4").strip()
    try:
        n = int(raw)
    except ValueError:
        n = 4
    return max(1, min(16, n))


def _tail_text(path: Path, max_bytes: int) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    if len(data) <= max_bytes:
        return data.decode("utf-8", errors="replace")
    return data[-max_bytes:].decode("utf-8", errors="replace")


def collect_log_stream(root: Path) -> str:
    """Concatenate tails of configured logs (bounded)."""
    per = int(float(os.environ.get("ABRASAX_LOG_TAIL_BYTES", "6000")))
    total_cap = int(float(os.environ.get("ABRASAX_LOG_STREAM_CAP", "48000")))
    extra = os.environ.get("ABRASAX_LOG_PATHS", "").strip()
    paths: List[Path] = []
    if extra:
        for part in extra.split(","):
            p = (root / part.strip()).resolve()
            if p.is_file():
                paths.append(p)
    defaults = [
        root / "agents" / "logs",
        root / "15_LLM_PRETRAIN" / "results.tsv",
        root / "agents" / "nlm_swarm" / "results",
    ]
    for d in defaults:
        if d.is_dir():
            for f in sorted(d.glob("*.log"))[-5:]:
                paths.append(f)
        elif d.is_file():
            paths.append(d)
    seen = set()
    uniq: List[Path] = []
    for p in paths:
        if p in seen:
            continue
        seen.add(p)
        uniq.append(p)
    chunks: List[str] = []
    used = 0
    for p in uniq:
        if used >= total_cap:
            break
        if not p.is_file():
            continue
        try:
            if p.stat().st_size == 0:
                continue
        except OSError:
            continue
        piece = _tail_text(p, min(per, total_cap - used))
        if not piece.strip():
            continue
        block = f"### LOG FILE: {p.relative_to(root)}\n```\n{piece}\n```\n"
        if used + len(block) > total_cap:
            block = block[: total_cap - used]
        chunks.append(block)
        used += len(block)
    return "\n".join(chunks) if chunks else "(no log samples)"


def _chunk_id_for_path(rel: str, n_chunks: int) -> int:
    h = hashlib.md5(rel.encode("utf-8", errors="replace")).hexdigest()
    return int(h[:8], 16) % n_chunks


def _scan_roots(root: Path) -> List[Path]:
    raw = os.environ.get("ABRASAX_AUTONOMOUS_SCAN_ROOTS", "").strip()
    if raw:
        dirs = [root / p.strip() for p in raw.split(",") if p.strip()]
        return [d for d in dirs if d.is_dir()]
    preferred = [
        root / "agents",
        root / "src",
        root / "15_LLM_PRETRAIN",
        root / "OBSIDIAN_NEURAL_OS",
    ]
    found = [d for d in preferred if d.is_dir()]
    return found if found else [root]


def _walk_one_subtree(sub: Path, root: Path, skip: set[str], out: List[Path], max_total: int) -> None:
    for dirpath, dirnames, filenames in os.walk(sub, topdown=True):
        parts = Path(dirpath).parts
        if any(x in skip for x in parts):
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d not in skip]
        for name in filenames:
            suf = Path(name).suffix.lower()
            if suf not in CODE_SUFFIX and name not in ("Dockerfile", "Makefile"):
                continue
            full = Path(dirpath) / name
            try:
                full.relative_to(root)
            except ValueError:
                continue
            try:
                if full.stat().st_size > 400_000:
                    continue
            except OSError:
                continue
            out.append(full)
            if len(out) >= max_total:
                return


def _collect_repo_file_paths(root: Path, max_total: int, skip: set[str]) -> List[Path]:
    """Walk only high-signal subtrees (fast); override with ABRASAX_AUTONOMOUS_SCAN_ROOTS."""
    out: List[Path] = []
    root = root.resolve()
    for sub in _scan_roots(root):
        _walk_one_subtree(sub.resolve(), root, skip, out, max_total)
        if len(out) >= max_total:
            break
    return out


def _bucket_paths_by_chunk(paths: List[Path], root: Path, n_chunks: int) -> List[List[str]]:
    buckets: List[List[str]] = [[] for _ in range(n_chunks)]
    per = int(os.environ.get("ABRASAX_AUTONOMOUS_FILES_PER_SLICE", "40"))
    for p in paths:
        rel = str(p.relative_to(root))
        bid = _chunk_id_for_path(rel, n_chunks)
        if len(buckets[bid]) < per:
            buckets[bid].append(rel)
    return buckets


def _worker_read_files(args: Tuple[str, List[str], int, int]) -> str:
    root_s, rels, snip, chunk_idx = args
    root = Path(root_s)
    lines: List[str] = [f"## Slice {chunk_idx + 1} ({len(rels)} files)\n"]
    for rel in rels:
        fp = root / rel
        try:
            raw = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        body = raw if len(raw) <= snip else raw[:snip] + "\n... [truncated]\n"
        suf = fp.suffix
        lines.append(
            f"### {rel}\n```{suf[1:] if suf else 'text'}\n{body}\n```\n"
        )
    return "\n".join(lines)


def parallel_codebase_report(root: Path, workers: int) -> str:
    max_total = int(os.environ.get("ABRASAX_AUTONOMOUS_MAX_FILES_TOTAL", "160"))
    snip = int(os.environ.get("ABRASAX_AUTONOMOUS_SNIP_BYTES", "900"))
    paths = _collect_repo_file_paths(root, max_total, _skip_dirs())
    buckets = _bucket_paths_by_chunk(paths, root, workers)
    payloads = [
        (str(root), buckets[i], snip, i) for i in range(workers)
    ]
    parts: List[str] = []
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_worker_read_files, p) for p in payloads]
        for fut in as_completed(futs):
            parts.append(fut.result())
    parts.sort(key=lambda s: s[:20])
    return "\n".join(parts)


def _extract_json_object(text: str) -> Dict[str, Any]:
    text = text.strip()
    m = re.search(r"\{[\s\S]*\}\s*$", text)
    if not m:
        m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        return {}
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}


def run_cycle(*, open_ide: bool) -> Dict[str, Any]:
    root = _repo_root()
    workers = _max_workers()
    publish("autonomous", "cycle_start", {"workers": workers}, source="autonomous_loop")
    dev_log("autonomous", f"cycle start (workers={workers})")
    logs = collect_log_stream(root)
    report = parallel_codebase_report(root, workers)

    bus_ctx = ""
    if os.environ.get("ABRASAX_AUTONOMOUS_INCLUDE_BUS", "1").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    ):
        bus_ctx = format_tail_for_llm(int(os.environ.get("ABRASAX_AUTONOMOUS_BUS_LINES", "20")))

    system = (
        "You are the ABRASAX autonomous engineering brain. You receive (1) recent log tails, "
        "(2) parallel codebase slices from workers, and (3) recent agent-bus events (other loops).\n"
        "Goals: spot failures, propose minimal fixes, suggest LLM training improvements if relevant.\n"
        "You CANNOT click the Cursor IDE. Emit a single JSON object ONLY, no markdown fences, keys:\n"
        '{ "summary": string,\n'
        '  "actions": [ {"type":"open_file","path":"repo-relative/path.py"}, '
        '{"type":"note","text":"..."} ],\n'
        '  "autoresearch": boolean,\n'
        '  "autoresearch_note": string,\n'
        '  "patch_hint": string }\n'
        "Use autoresearch true only when a training/compression experiment in 15_LLM_PRETRAIN should run.\n"
        "Keep actions short (max 8 items)."
    )
    user = (
        f"=== LOG STREAM ===\n{logs}\n\n"
        f"=== AGENT BUS (recent) ===\n{bus_ctx}\n\n"
        f"=== PARALLEL CODEBASE ({workers} slices) ===\n{report}"
    )
    cap = int(float(os.environ.get("ABRASAX_AUTONOMOUS_USER_MAX_CHARS", "14000")))
    cap = max(4000, min(cap, 100_000))
    if len(user) > cap:
        user = user[:cap] + "\n\n... [user payload truncated for context window]\n"
    reply = chat_completion(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        max_tokens=min(4096, int(os.environ.get("ABRASAX_AUTONOMOUS_MAX_TOKENS", "2048"))),
    )
    data = _extract_json_object(reply)
    summary = str(data.get("summary") or reply[:2000])
    dev_log_block("autonomous", "LLM summary / raw head", summary[:8000])
    append_action({"type": "llm_cycle_summary", "summary": summary, "raw_json": data})

    for act in data.get("actions") or []:
        if not isinstance(act, dict):
            continue
        t = act.get("type")
        append_action({"type": f"model_{t}", **{k: v for k, v in act.items() if k != "type"}})
        if open_ide and t == "open_file" and act.get("path"):
            try_open_in_ide(str(act["path"]))

    if data.get("autoresearch") and os.environ.get(
        "ABRASAX_AUTONOMOUS_AUTORESEARCH", ""
    ).strip().lower() in ("1", "true", "yes", "on"):
        note = str(data.get("autoresearch_note") or "autonomous_loop")
        rc = run_autoresearch_once(note[:200])
        append_action({"type": "autoresearch_ran", "returncode": rc, "note": note})
        dev_log("autonomous", f"autoresearch_once rc={rc} note={note[:120]}")

    publish(
        "autonomous",
        "cycle_end",
        {"summary_head": summary[:500], "action_count": len(data.get("actions") or [])},
        source="autonomous_loop",
    )
    dev_log("autonomous", "cycle end")
    return {"summary": summary, "parsed": data}


def main() -> int:
    try_load_abrasax_env(__file__)
    ap = argparse.ArgumentParser(description="Autonomous log+code loop with parallel scan.")
    ap.add_argument("--once", action="store_true", help="Single cycle")
    ap.add_argument("--daemon", action="store_true", help="Repeat forever")
    ap.add_argument(
        "--interval",
        type=float,
        default=0.0,
        help="Seconds between daemon cycles (0 = no sleep)",
    )
    ap.add_argument(
        "--open-ide",
        action="store_true",
        help="Try cursor/code CLI for open_file actions (needs ABRASAX_CURSOR_CLI=1)",
    )
    args = ap.parse_args()

    def one() -> None:
        out = run_cycle(open_ide=args.open_ide)
        print(json.dumps({"ok": True, "summary": out["summary"][:500]}, indent=2))

    if args.daemon:
        while True:
            try:
                one()
            except KeyboardInterrupt:
                break
            except Exception as e:
                append_action({"type": "autonomous_error", "error": str(e)[:2000]})
                publish(
                    "autonomous",
                    "error",
                    {"error": str(e)[:2000]},
                    source="autonomous_loop",
                )
                dev_log("autonomous", f"cycle error: {e}")
                print("cycle error:", e)
            if args.interval > 0:
                time.sleep(args.interval)
        return 0

    try:
        one()
    except Exception as e:
        append_action({"type": "autonomous_error", "error": str(e)[:2000]})
        publish(
            "autonomous",
            "error",
            {"error": str(e)[:2000]},
            source="autonomous_loop",
        )
        print("error:", e)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
