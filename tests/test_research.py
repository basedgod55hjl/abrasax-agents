"""Hook 15_LLM_PRETRAIN autoresearch: absent in this repo, so it no-ops."""
from __future__ import annotations

from abrasax_agents.hub import research


def test_missing_pretrain_returns_minus_one():
    assert research.run_autoresearch_once("test") == -1
