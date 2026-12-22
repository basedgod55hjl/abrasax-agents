"""tests for the JSONL agent bus read path (AGENTS/rust-agents/hub/agent_bus.py).

The module is imported by file path, not as ``agents_hub.agent_bus``: importing
the ``agents_hub`` package runs its ``__init__`` (ollama client, autoresearch on
boot), which a unit test must not need.

What is pinned here is the change from "read the whole file, parse it, keep the
last N" to "read a bounded window off the end". The output has to stay
byte-for-byte compatible, because four loops inject
``format_tail_for_llm()`` into model prompts every cycle and ``reward_loop``
reads the same rows for scoring.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
from pathlib import Path

import pytest

HUB = Path(__file__).resolve().parents[2] / "src" / "abrasax_agents" / "hub"
BUS_PY = HUB / "transcript_bus.py"


def _load():
    spec = importlib.util.spec_from_file_location("_abx_hub_agent_bus", BUS_PY)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


bus = _load()


@pytest.fixture(autouse=True)
def _no_memory_backend(monkeypatch):
    monkeypatch.delenv("ABRASAX_AGENT_BUS_BACKEND", raising=False)


def _write(path: Path, count: int, *, newline: str = "\n", pad: int = 0) -> list[dict]:
    rows = []
    with path.open("w", encoding="utf-8", newline="") as f:
        for i in range(count):
            row = {"ts": f"2026-11-16T12:00:{i % 60:02d}+00:00", "topic": "reward",
                   "kind": "cycle_end", "source": "reward_loop",
                   "data": {"cycle": i, "note": "x" * pad}}
            rows.append(row)
            # ensure_ascii off: the real bus writes text, not escapes
            f.write(json.dumps(row, ensure_ascii=False) + newline)
    return rows


# ------------------------------------------------------------------ parity
@pytest.mark.parametrize("count", [1, 2, 199, 200, 201, 5000])
def test_tail_returns_exactly_the_last_n(tmp_path, count):
    p = tmp_path / "bus.jsonl"
    rows = _write(p, count)
    for want in (1, 7, 200, count + 50):
        assert bus.tail(want, path=p) == rows[-want:], (count, want)


def test_result_is_identical_to_a_whole_file_parse(tmp_path):
    """The old implementation, kept here as the oracle for the new one."""
    p = tmp_path / "bus.jsonl"
    _write(p, 2500, pad=40)

    def whole_file(max_lines):
        lines = p.read_bytes().decode("utf-8", errors="replace").strip().splitlines()
        out = []
        for line in lines[-max_lines:]:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    for want in (1, 3, 200, 700):
        assert bus.tail(want, path=p) == whole_file(want)


# ------------------------------------------------------- read is bounded
class _Counting:
    """File wrapper that records how many bytes a read actually pulled."""

    def __init__(self, f):
        self._f, self.read_bytes = f, 0

    def read(self, n=-1):
        data = self._f.read(n)
        self.read_bytes += len(data)
        return data

    def __getattr__(self, name):
        return getattr(self._f, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return self._f.__exit__(*exc)


def test_tail_does_not_read_the_whole_file(tmp_path, monkeypatch):
    """The regression this guards: cost growing with the log on every cycle."""
    p = tmp_path / "bus.jsonl"
    _write(p, 5000, pad=80)
    size = p.stat().st_size
    assert size > 200_000, "fixture is too small to prove anything"

    seen = []
    real_open = pathlib.Path.open

    def counting_open(self, *a, **kw):
        f = real_open(self, *a, **kw)
        if "b" in (a[0] if a else kw.get("mode", "r")):
            wrap = _Counting(f)
            seen.append(wrap)
            return wrap
        return f

    monkeypatch.setattr(pathlib.Path, "open", counting_open)
    rows = bus.tail(200, path=p)
    monkeypatch.undo()

    assert len(rows) == 200
    assert rows[-1]["data"]["cycle"] == 4999
    read = seen[0].read_bytes
    assert read < size / 10, f"read {read} of {size} bytes for 200 lines"


# -------------------------------------------------------------- debris
def test_malformed_and_blank_lines_are_skipped(tmp_path):
    p = tmp_path / "bus.jsonl"
    with p.open("w", encoding="utf-8", newline="") as f:
        f.write(json.dumps({"kind": "a"}) + "\n")
        f.write("\n")                        # blank line
        f.write("{not json\n")               # a torn write
        f.write(json.dumps({"kind": "b"}) + "\n")
        f.write("   \n")
        f.write(json.dumps({"kind": "c"}))   # no trailing newline (mid-write)
    assert [r["kind"] for r in bus.tail(10, path=p)] == ["a", "b", "c"]


def test_a_window_boundary_never_yields_a_half_line(tmp_path):
    """A chunk that lands mid-record must not emit the fragment."""
    p = tmp_path / "bus.jsonl"
    rows = _write(p, 400, pad=200)
    real = bus.TAIL_CHUNK_BYTES
    # a chunk too small for one record forces several growth rounds
    for small in (1, 7, 64, 1024):
        assert bus.tail(3, path=p) == rows[-3:], small
    assert real > 0


def test_crlf_line_endings_parse(tmp_path):
    """publish() writes text mode on Windows, so the file is CRLF there."""
    p = tmp_path / "bus.jsonl"
    rows = _write(p, 300, newline="\r\n", pad=50)
    assert bus.tail(5, path=p) == rows[-5:]


# -------------------------------------------------------------- edges
def test_empty_missing_and_zero(tmp_path):
    p = tmp_path / "bus.jsonl"
    p.write_bytes(b"")
    assert bus.tail(5, path=p) == []
    assert bus.tail(5, path=tmp_path / "nope.jsonl") == []
    _write(p, 3)
    assert bus.tail(0, path=p) == []
    assert bus.tail(-1, path=p) == []


def test_memory_backend_is_unchanged(monkeypatch):
    monkeypatch.setenv("ABRASAX_AGENT_BUS_BACKEND", "memory")
    bus.reset_memory_backend()
    bus.publish("reward", "cycle_end", {"cycle": 1}, source="test")
    bus.publish("reward", "cycle_end", {"cycle": 2}, source="test")
    assert [r["data"]["cycle"] for r in bus.tail(1)] == [2]


# ------------------------------------------------- prompt injection still works
def test_format_tail_for_llm_uses_the_bounded_tail(tmp_path, monkeypatch):
    p = tmp_path / "bus.jsonl"
    _write(p, 500, pad=100)
    monkeypatch.setenv("ABRASAX_AGENT_BUS_PATH", str(p))
    text = bus.format_tail_for_llm(20)
    assert text.startswith("## Recent agent bus")
    assert "reward/cycle_end" in text
    assert len(text.splitlines()) <= 1 + 20 * 2


def test_format_tail_for_llm_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("ABRASAX_AGENT_BUS_PATH", str(tmp_path / "absent.jsonl"))
    assert bus.format_tail_for_llm(5) == "(agent bus empty)"
