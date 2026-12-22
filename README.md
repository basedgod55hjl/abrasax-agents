# abrasax-agents

Agent runtime for ABRASAX: role specs, provider hub for LM Studio and remote models, message buses, framed IPC, MCP bridge.

[![CI](../../actions/workflows/ci.yml/badge.svg)](../../actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

## Status

Pre-1.0 (0.y.z): the API is not frozen and may change in any minor release. Runs on Windows 11 today; tests run in CI on `windows-latest` because the IPC layer uses Windows named pipes.

## Quickstart

```bash
pip install -e ".[dev]"
abrasax-agents roles list          # 45 packaged role specs
abrasax-agents policy --json       # local-first routing state
pytest -q                          # deterministic; no paid API calls
```

Local chat goes to LM Studio on the OpenAI-compatible endpoint; keys are read from the environment (or a local `.env` you never commit). No key is ever required for the test suite.

## Add a role

Drop a spec in `src/abrasax_agents/roles/<id>-<name>.md`, register it in `roles/registry.json` if it should be routed to by default, then run `python scripts/replay.py --all --offline`. Role specs and prompts are reviewed like code.

## Layout

```text
src/abrasax_agents/runtime/   loop.py, agent_core.py (AbraxAgent, coordinator loop)
src/abrasax_agents/hub/       lmstudio.py, lmstudio_auth.py, providers.py, model_policy.py,
                              agent_bus.py, transcript_bus.py, cursor_bridge.py, dev_stream_log.py
src/abrasax_agents/bus/       ipc.py (Windows AF_PIPE), wire.py (json/msgpack codec), schema.py
src/abrasax_agents/tools/     registry.py (tool + MCP catalog)
src/abrasax_agents/roles/     45 role doctrine files + registry.json
mcp/                          MCP stdio servers
config/llm/providers.json     provider table + routing policy (no secrets, env names only)
docs/agents/                  architecture: AGENTS-MAP.md, roles.md, ipc.md, mcp.md, routing.md
```

## Contracts

- `config/llm/providers.json` is the single provider table: local providers first, paid providers only when the policy allows a fallback. Environment variable names only; values come from the environment.
- `abrasax_agents.bus.wire` frames are length-prefixed; JSON is always available, msgpack is used when installed (`pip install -e ".[codecs]"`).
- Role `id -> task` routing lives in `roles/registry.json`.

## Contributing / Security

See [CONTRIBUTING.md](CONTRIBUTING.md) and [.github/SECURITY.md](.github/SECURITY.md). Report vulnerabilities privately.

## License

MIT — see [LICENSE](LICENSE). "ABRASAX" is a trademark; the license grants no brand rights.
