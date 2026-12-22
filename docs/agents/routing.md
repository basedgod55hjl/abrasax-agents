# Provider routing and model policy

`config/llm/providers.json` lists providers with `local: true|false`, `base_url`, model ids and the *names* of
environment variables holding keys (`api_key_env`). No key is stored in the repo.

`hub/model_policy.py` decides the mode on every call:

- `local_only` while any local provider is up (`local_switch_when_up`, default true).
- otherwise the configured `policy.mode` (`local_first` / `local_only` / `auto` → treated as `local_first`);
- `paid_fallback` defaults to false; a paid provider is only allowed if the mode is not `local_only` *and* the flag is true.

CLI: `abrasax-agents policy` / `--json` / `--write`. `ABRASAX_PROVIDERS_CONFIG` and `ABRASAX_LLM_MODE` override paths/state.
