"""Transcript bus path resolution and memory backend."""
from __future__ import annotations

import json

from abrasax_agents.hub import transcript_bus as tb


def test_memory_backend_records_publish(monkeypatch, tmp_path):
    monkeypatch.setenv("ABRASAX_AGENT_BUS_BACKEND", "memory")
    tb.reset_memory_backend()
    tb.publish("test", "cycle_start", {"x": 1}, source="pytest")
    rows = tb.read_memory_backend()
    assert rows and rows[-1]["topic"] == "test" and rows[-1]["data"] == {"x": 1}
    tb.reset_memory_backend()


def test_file_backend_follows_env(monkeypatch, tmp_path):
    monkeypatch.delenv("ABRASAX_AGENT_BUS_BACKEND", raising=False)
    target = tmp_path / "bus" / "x.jsonl"
    monkeypatch.setenv("ABRASAX_AGENT_BUS_PATH", str(target))
    assert tb.bus_path() == target
    tb.publish("test", "cycle_end", {"n": 2}, source="pytest")
    row = json.loads(target.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert row["topic"] == "test" and row["kind"] == "cycle_end"
