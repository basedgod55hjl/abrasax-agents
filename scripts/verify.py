"""Import every module, list roles, print the routing mode without probing."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

MODULES = [
    "abrasax_agents", "abrasax_agents.cli", "abrasax_agents.roles",
    "abrasax_agents.hub.agent_bus", "abrasax_agents.hub.transcript_bus",
    "abrasax_agents.hub.lmstudio", "abrasax_agents.hub.lmstudio_auth",
    "abrasax_agents.hub.providers", "abrasax_agents.hub.model_policy",
    "abrasax_agents.hub.research", "abrasax_agents.runtime.agent_core",
    "abrasax_agents.runtime.loop", "abrasax_agents.bus.wire", "abrasax_agents.bus.schema",
    "abrasax_agents.bus.ipc", "abrasax_agents.tools.registry",
]


def main() -> int:
    for m in MODULES:
        importlib.import_module(m)
    from abrasax_agents import roles
    from abrasax_agents.hub import model_policy as mp
    state = mp.snapshot(up_ids=[], write_state=False)
    print(f"imports={len(MODULES)} roles={len(roles.list_roles())} mode={state['mode']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
