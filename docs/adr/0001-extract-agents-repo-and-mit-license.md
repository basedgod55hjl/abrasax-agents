# 0001 — Extract abrasax-agents as a standalone MIT repo

- Status: accepted (2026-12-22)
- Context: ABRASAX lived in one 17 GB-history checkout whose `pyproject.toml` already claimed MIT, but with no
  `LICENSE` file. Design doc `DOC/REPO-DESIGN-20261222.md` splits it into five repos named `abrasax-<function>`.
- Decision: this repo is assembled fresh (`git init -b main`) from `AGENTS/`, `docs/agents/`, `MCP/servers/`,
  the agent runtime pieces and the IPC codec/IPC modules; the MIT `LICENSE` text is added at root; history is not
  carried over.
- Consequences: no history before 0.1.0; license stays MIT as the manifest declared; a fresh license change would
  need another ADR. `abrasax-agents` owns role specs, routing, buses, IPC and the MCP bridge; shared math contracts
  belong to `abrasax-core` when it exists.
