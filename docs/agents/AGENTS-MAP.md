> Historical map from the original ABRASAX checkout, adjusted for this repo's layout.

# AGENTS — Map (post-reorganization 2026-10-17)

`C:\ABRASAX\AGENTS\` is the agent brain of ABRASAX: role definitions, in-process
runtime, swarm engines, harnesses, skills, and launch scripts.

## Root package (kept importable — DO NOT nest)

| Item | What it is |
|---|---|
| `__init__.py` | In-process agent registry: `AGENT_REGISTRY`, `get_agent`, `list_agents`, `find_agents_by_capabilities`. 13 concrete agents (code-architect, code-reviewer, test-engineer, security-sentinel, reasoner-master, research-director, optimization-engine, data-analyst, memory-manager, tool-distributor, synthesizer, tech-lead, singularity-bridge). Imported by `automation/swarm_orchestrator.py` as `import agents` / `from agents import`. |
| `agent_core.py` | `AbraxAgent`, `AgentTask`, `AgentResult`, `AgentCore.check_dep`. Deterministic offline execution; LLM pipe hook documented (LM Studio named pipe, gemma-4-e4b config in registry history). JEV decision hooks (`abrasax_jev.decide/yesno`) wired but optional. |
| `hub\` | Hub daemon layer: LM Studio chat client (`ollama_client.py`), gateway env config (`config_gateways.py` — reads `config/gateways.json`, exports `ABRASAX_GATE_CLAWDBOT` / `ABRASAX_GATE_AGENT_ZERO`). **BROKEN: `__init__.py` imports `.agent_bus` (publish/subscribe) but `agent_bus.py` is missing — rebuild item.** |
| `PURPOSE.md` | Original note: mirror of `.claude/agents`; `46-tech-lead.md` lives here only. |
| `AGENTS-MAP.md` | This file. |

## Categories

| Dir | Contents | Notes |
|---|---|---|
| `ROLES\` | 46 numbered role definitions `01-architect` … `46-tech-lead` + `registry.json` (routing: code_review→02, security→03, architecture→01, docs→05, testing→04, research→13, memory→15, orchestration→45; default provider qwen3.5-9b-abliterated; collaboration protocol: max 4 parallel, no self-approval, 5 verification passes). `46-tech-lead.md` = full build-swarm orchestrator spec (task model, scaling policy, quality gates, swarm protocol, never-list). Claude/Task-tool agent format. |
| `SWARM\` | `ABRASAX-SWARM-AI` (canonical AI engine: `_MASTER_AUTONOMY.py` 39KB, `_3NODE_F_LOGIC_ENTANGLE.py`, `_TRIUNE_AWARENESS.py`, `_full_bridge.py`, `abrasax_ultimate_wire.py`, service host, self_build, telemetry, dotnet_bridge, e2e_boot; `src/engine_core.py`; `tests/` test_engine/test_f_logic/test_triune; `docs/API.md`+`ARCHITECTURE.md`; logs). `ABRASAX-SWARM-SYS32` (stub: README only + logs). |
| `HARNESS\` | `abrasax-harness`: `agent_harness.py` + `agent_harness_hell_bound.py` + `harness_manifest.json` (OSIRISBLXCK_AGENT_HARNESS_HELL_BOUND v12.1; GitHub user basedgod55hjl; repos ABRASAX / ABRASAX_DATA / ABRASAX_SCRIPTS pushed; 58 repos scanned; soul fingerprint 636cb072…; notebooklm-mcp-cli among readonly forks). |
| `TS-SWARM\` | `ABRASAX-Agents`: TypeScript swarm — 10 modules (tools 26KB, engine 19KB, api, terminal, memory, skills, diagnostics, config, hex, swarm) in root AND identical copies in `src\` (verified SAME by hash); logs from model reconciliation 2026-10-12. PHI 1.618…, K 0.618…, PRIMAL_HEX `4f5349524953424c58434b`. |
| `CORE-LABS\` | `ABRASAX-core`: experiments — `router\model-router.js`, `sovereign\runtime`, `src\main.rs` (Rust core), `ts_skill_swarm\` + `ts_swarm\` (TS swarm prototypes w/ package.json), `ui\` (MIXED JUNK: C++ stdlib headers, mplstyle, ttf, web3 — needs triage). |
| `DEVOPS\` | `ABRASAX-DevOps`: deployment plan (23KB), SAFE_LAUNCH (37KB ps1), service scripts, `create_system_integration.ps1` (44KB), `src\` copies (production.ps1/service/integration DIFFER from root versions — two generations), e2e boot. |
| `SKILLS\` | `source-skills`: 30 skill dirs (abby-phi-calibration, abrasax-build-verify, abraxas-self-rebuild, k-calibration-optimizer, vscode-ide-control, 2030-llm-exploitation-paper + mirrored Hermes categories: apple, autonomous-ai-agents, computer-use, creative, email, github, hermes, media, mlops, note-taking, productivity, research, smart-home, social-media, software-development…), `INDEX.md` (full catalog), `registry.json` (5 workflow skills: discover-project, document-module, code-review, extract-research, validate-changes), `claude_skills_catalog.json` (119KB), `toolbox_v5_manifest.json` (133KB), hermes/ = 13 ABRASAX subsystem identity docs (7D_MANIFOLD, XOR_BRAIN, GATEWAY_API :9000, NEXUS_MEMORY, QUANTUM_ORACLE…), loose skills: abrasax_self_heal, b264_compute_pipeline (+.py), hex_coupling_sync. |
| `SCRIPTS\` | `ABRASAX_SCRIPTS` (canonical, NEWER gen — has gpu/, repos/harness_manifest, vlc media_stack w/ CUDA+TensorRT binaries, vlc pipeline/profiles/scripts/streamout incl. `_BAK-hermes-20261010`) + `ABRASAX-DATA` (legacy gen — unique: vlc playlists x13, nexus_components.json, xspf analysis docs, screen.png, vision_query.json). 24 overlapping files DIFFER (VLC launcher scripts, GRAYDIENT_OMEGA.bat, logs) — merge pending user decision. |
| `SYSTEM32\` | `ABRASAX-System32-AI`: README (system32 AI DLL bridge / SmartScreen / Defender wire spec), `smartscreen_tools.ts`, .github ci. Nested ecosystem clone shells (empty READMEs) remain inside — trim candidates. |
| `ARTIFACTS\` | Scan/work products: `discovery_state.json` (955KB file-hash index) + `.repaired`, AVX-512 extraction (3 ps1 + export json + dedup synthesis report), slice3 scan tools + outputs, `imgui_texture_agent.py` (86KB — expert ImGui texture-loading code generator, all backends GL/DX9/11/12/Vulkan/WebGPU/SDL). |
| `ARCHIVE\` | `_from-source\` (3 redundant snapshot dirs: harness manifest identical by hash, SWARM-AI subset of canonical, SYS32 README identical), `empty-shells\` (core-v2, ecosystem, ecosystem-v2, SWARM-ABRASAX, OSIRISBLXCK-CORE-v2 — all 0 files; names exist as GitHub repos per harness manifest), `ui-shell\` (ABRASAX-UI plan stub: README lists imgui/live dashboards — code never materialized here, real UI = `C:\ABRASAX\UI`), `baks\` (registry.json.bak x2), `_ARCHIVED-2026-09-06.txt` marker. |
| `08_AI_AGENTS\` | Numbered-spine index stub (README+PURPOSE) → canonical code = this AGENTS package + `automation/`. Kept for spine map compat. |

## Known breaks / rebuild TODOs (updated 2026-10-17)

RESOLVED: agent_bus.py rebuilt (pub/sub, JEV-gated) ✓ · SWARM-AI engine wired into `ENGINE\abrasax_engine` package ✓ · TS root/src dup deleted ✓ · DevOps 2 gens merged (newest-won, losers in `_older\`) ✓ · SCRIPTS/DATA folded (DATA → `_data-generation`) ✓ · core ui junk archived ✓ · ROLES wired via `agents\roles.py` bridge ✓ · LLM power live (`hub\llm_router.py`: LM Studio :1234 + NVIDIA NIM 2-key rotation + XPL api.experientiallabs.ai, JEV-gated; see `DOC\llm-power-system.md`) ✓ · RUST\ABRASAX dissolved (agents→`rust-agents`, skills→`SKILLS\rust-skills`, orchestration→`orchestration-rust`) ✓ · UI shells consolidated (`UI\abrasax-ui` sole UI repo) ✓

STILL OPEN:
1. `registry.json` default provider `qwen3.5-9b-abliterated` stale → live default is lfm2.5-1.2b instant via llm_router (see CONFIG\llm\providers.json); sync ROLES registry.
2. GitHub remote names (ABRASAX, ABRASAX_DATA, ABRASAX_SCRIPTS, *-v2) in `HARNESS\abrasax-harness\harness_manifest.json` — decide repo mapping for rebuild.
