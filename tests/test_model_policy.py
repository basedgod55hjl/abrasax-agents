"""Local-first routing: local_only while a local model endpoint is up."""
from __future__ import annotations

import pytest

from abrasax_agents.hub import model_policy as mp

CFG = {
    "providers": {
        "lmstudio": {"local": True, "base_url": "http://127.0.0.1:1234/v1"},
        "deepseek": {"local": False},
        "nvidia": {"local": False},
    },
    "policy": {"mode": "local_first", "local_switch_when_up": True, "paid_fallback": True},
}


def test_local_ids_only_lists_probeable_local_providers():
    assert mp.local_ids(CFG) == ["lmstudio"]
    assert "lmstudio" not in mp.paid_ids(CFG)


@pytest.mark.parametrize("up,expected", [
    (["lmstudio"], "local_only"),
    ([], "local_first"),
    (["deepseek"], "local_first"),
])
def test_mode_for(up, expected):
    assert mp.mode_for(up, CFG["policy"], CFG) == expected


def test_paid_allowed_only_outside_local_only():
    pol = CFG["policy"]
    assert mp.paid_allowed("local_first", pol) is True
    assert mp.paid_allowed("local_only", pol) is False


def test_paid_fallback_off_blocks_paid():
    pol = {"mode": "local_first", "local_switch_when_up": False, "paid_fallback": False}
    assert mp.paid_allowed("local_first", pol) is False


def test_snapshot_with_explicit_up_ids_does_not_probe(tmp_path, monkeypatch):
    cfg_file = tmp_path / "providers.json"
    cfg_file.write_text(__import__("json").dumps(CFG), encoding="utf-8")
    monkeypatch.setattr(mp, "CFG", cfg_file)
    monkeypatch.delenv("ABRASAX_LLM_MODE", raising=False)
    state = mp.snapshot(up_ids=[], write_state=False)
    assert state["mode"] in mp.MODES
    assert state["local"] == {"lmstudio": False}
    assert state["paid_allowed"] is True


def test_env_override_wins(tmp_path, monkeypatch):
    cfg_file = tmp_path / "providers.json"
    cfg_file.write_text(__import__("json").dumps(CFG), encoding="utf-8")
    monkeypatch.setattr(mp, "CFG", cfg_file)
    monkeypatch.setenv("ABRASAX_LLM_MODE", "local_only")
    assert mp.effective_mode()[0] == "local_only"
