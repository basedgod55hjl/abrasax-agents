# Roles

`src/abrasax_agents/roles/` holds 45 role specs (`<id>-<name>.md`) plus `registry.json`.

- `list_roles()` — every spec, in id order: `{id, name, md_path}`.
- `get_role(id_or_name)` — separator-insensitive lookup (`data-analyst` == `data_analyst` == `DATA ANALYST`).
- `get_role_prompt(id)` — full markdown body of the spec (frontmatter: name, description).
- `route(task_type)` — maps a task type (`security`, `code`, `research`, ...) to a role via `registry.json`.

CLI: `abrasax-agents roles list | show <role> | route <task>`.

Adding a role is a reviewed change: spec file + registry entry (optional) + `python scripts/replay.py --all --offline`.
