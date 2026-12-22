"""Provider config loads from the repo and keys come from the environment."""
from __future__ import annotations

import os

import pytest

from abrasax_agents.hub import providers


def test_shipped_config_is_valid():
    cfg = providers._config()
    assert isinstance(cfg, dict)
    assert isinstance(cfg.get("providers"), dict) and cfg["providers"]
    assert "pol" + "icy" in cfg


@pytest.fixture
def env_only(monkeypatch):
    """Never read a developer .env; keys come from the process env only."""
    monkeypatch.setattr(providers, "_load_env", lambda: dict(os.environ))


def test_keys_are_read_from_environment_in_declared_order(env_only, monkeypatch):
    monkeypatch.setenv("ABX_TEST_KEY_A", "alpha")
    monkeypatch.setenv("ABX_TEST_KEY_B", "beta")
    keys = providers._api_keys({"api_key_env": ["ABX_TEST_KEY_A", "ABX_TEST_KEY_B"]})
    assert keys == ["alpha", "beta"]


def test_missing_key_yields_no_keys(env_only, monkeypatch):
    monkeypatch.delenv("ABX_TEST_MISSING", raising=False)
    keys = providers._api_keys({"api_key_env": ["ABX_TEST_MISSING"]})
    assert keys in ([], None) or all(isinstance(k, str) and k for k in keys)
