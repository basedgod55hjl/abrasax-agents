"""Every public module must import on a clean checkout."""
from __future__ import annotations

import importlib

import pytest

MODULES = [
    "abrasax_agents",
    "abrasax_agents.cli",
    "abrasax_agents.roles",
    "abrasax_agents.hub",
    "abrasax_agents.hub.agent_bus",
    "abrasax_agents.hub.transcript_bus",
    "abrasax_agents.hub.config_gateways",
    "abrasax_agents.hub.cursor_bridge",
    "abrasax_agents.hub.dev_stream_log",
    "abrasax_agents.hub.lmstudio",
    "abrasax_agents.hub.lmstudio_auth",
    "abrasax_agents.hub.model_policy",
    "abrasax_agents.hub.providers",
    "abrasax_agents.hub.research",
    "abrasax_agents.runtime",
    "abrasax_agents.runtime.agent_core",
    "abrasax_agents.runtime.loop",
    "abrasax_agents.bus",
    "abrasax_agents.bus.wire",
    "abrasax_agents.bus.schema",
    "abrasax_agents.bus.ipc",
    "abrasax_agents.tools",
    "abrasax_agents.tools.registry",
]


@pytest.mark.parametrize("name", MODULES)
def test_module_imports(name):
    importlib.import_module(name)
