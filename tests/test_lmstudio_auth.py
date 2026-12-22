"""LM Studio auth header lookup."""
from __future__ import annotations

from abrasax_agents.hub import lmstudio_auth


def test_env_names_known():
    assert isinstance(lmstudio_auth.ENV_NAMES, (tuple, list))
    assert "LM_STUDIO_API_KEY" in lmstudio_auth.ENV_NAMES


def test_auth_headers_uses_environment(monkeypatch):
    if not hasattr(lmstudio_auth, "auth_headers"):
        return
    for n in lmstudio_auth.ENV_NAMES:
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setenv("LM_STUDIO_API_KEY", "test-token-value")
    headers = lmstudio_auth.auth_headers()
    assert headers.get("Authorization") == "Bearer test-token-value"
