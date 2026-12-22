"""abrasax-agents — the agent layer of the ABRASAX stack.

Public surface:

* :mod:`abrasax_agents.roles`      — role doctrine + routing
* :mod:`abrasax_agents.hub`        — buses, local LM Studio client, provider routing
* :mod:`abrasax_agents.runtime`    — AbraxAgent core, autonomous coordinator
* :mod:`abrasax_agents.bus`        — framed IPC (Windows named pipes) + wire codec
* :mod:`abrasax_agents.tools`      — tool / MCP catalog
"""
from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
