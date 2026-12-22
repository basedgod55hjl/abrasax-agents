# Contributing

1. Open an issue or draft PR first for anything that changes a contract (wire format, provider table fields, role registry shape).
2. Branch from `main`, keep commits linear (squash merge).
3. `pip install -e ".[dev]"` then `pytest -q`. CI runs the same suite on Windows.
4. Role specs and prompts are reviewed like code: no credentials, no instructions that override the security section of a role.
5. Never commit secrets. Tests must not read a developer `.env`; use `monkeypatch` and synthetic keys.
6. Update `CHANGELOG.md` under `Unreleased` when behaviour changes.

Pre-1.0: no deprecation window is promised; breaking changes bump the minor version.
