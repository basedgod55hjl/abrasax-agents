# Changelog

Format follows keep-a-changelog; versions follow semver with 0.y.z meaning pre-1.0.

## Unreleased

## 0.1.0 — 2026-12-22

- First public cut of the agent layer, extracted from the monolithic ABRASAX checkout.
- Roles: 45 role specs + registry, `roles.list_roles()/route()`.
- Hub: LM Studio client (`lmstudio.py`), provider router (`providers.py`), local-first policy (`model_policy.py`),
  in-memory pub/sub bus (`agent_bus.py`), append-only transcript bus (`transcript_bus.py`).
- Runtime: `agent_core.py`, `loop.py`.
- Bus: framed IPC over Windows named pipes (`ipc.py`), json/msgpack wire codec (`wire.py`), request schema (`schema.py`).
- Tools: tool + MCP catalog (`tools/registry.py`); MCP stdio servers under `mcp/`.
- CLI: `abrasax-agents policy|roles|ask|ipc`.
- MIT license.
