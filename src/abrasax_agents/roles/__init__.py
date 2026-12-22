"""roles — bridge between the 46 ROLES doctrine files and the runtime.

Reads roles/registry.json + the numbered role .md files and
exposes them to agent_core / agents_hub / ENGINE:

    from abrasax_agents.roles import route, get_role_prompt, list_roles
    spec = route("security")        # -> 03-sentinel spec
    prompt = get_role_prompt("03")

Stdlib only. Fails soft: missing registry/roles return empty results,
never raise, so the swarm can boot without doctrine present.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_ROLES_DIR = Path(__file__).resolve().parent
_REGISTRY_PATH = _ROLES_DIR / "registry.json"


def load_registry() -> dict:
    try:
        return json.loads(_REGISTRY_PATH.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return {}


def list_roles() -> list[dict]:
    """All role .md files present in roles/, parsed for id/name."""
    out = []
    for md in sorted(_ROLES_DIR.glob("*.md")):
        stem = md.stem
        role_id = stem.split("-", 1)[0] if "-" in stem else stem
        name = stem.split("-", 1)[1] if "-" in stem else stem
        out.append({"id": role_id, "name": name, "md_path": str(md)})
    return out


def _norm(s: str) -> str:
    """Separator-insensitive key: data-analyst == data_analyst == DATA ANALYST."""
    return s.lower().removesuffix(".md").replace("_", "-").replace(" ", "-")


def get_role(role_id: str) -> dict | None:
    rid = _norm(role_id)
    for r in list_roles():
        if (_norm(r["id"]) == rid or _norm(r["name"]) == rid
                or _norm(f"{r['id']}-{r['name']}") == rid):
            return r
    return None


def get_role_prompt(role_id: str) -> str:
    r = get_role(role_id)
    if not r:
        return ""
    try:
        return Path(r["md_path"]).read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return ""


def route(task_type: str) -> dict | None:
    """Map a task type to its role spec via registry.json routing table.

    Falls back to scanning registry dicts for a matching 'name'/'type'.
    """
    reg: dict[str, Any] = load_registry()
    if not reg:
        return None
    routing = reg.get("routing") or {}
    hit = routing.get(task_type.lower())
    if hit:
        full = str(hit)
        return (get_role(full) or get_role(full.split("-", 1)[0])
                or {"id": full.split("-", 1)[0], "name": task_type})
    # fallthrough: search any list/dict entries mentioning the task type
    needle = task_type.lower()
    for key, val in reg.items():
        if isinstance(val, (list, dict)) and needle in json.dumps(val).lower():
            return {"id": str(key), "name": key, "registry_hint": val}
    return None


def providers() -> dict:
    reg = load_registry()
    return {"default": reg.get("defaultProvider") or reg.get("default_provider")
            or reg.get("default_model"),
            "protocol": reg.get("collaborationProtocol")
            or reg.get("collaboration_protocol") or reg.get("protocol")}


if __name__ == "__main__":
    import sys
    print(json.dumps({"roles": len(list_roles()),
                      "routing": list((load_registry().get("routing") or {}).keys()),
                      "providers": providers()}, indent=2))
    if len(sys.argv) > 1:
        print("route:", route(sys.argv[1]))
