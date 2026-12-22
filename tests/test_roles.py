"""Role doctrine loads from package data and routes by task."""
from __future__ import annotations

from abrasax_agents import roles


def test_roles_are_packaged():
    found = roles.list_roles()
    assert len(found) == 45
    assert all({"id", "name", "md_path"} <= set(r) for r in found)


def test_registry_is_valid_json():
    reg = roles.load_registry()
    assert isinstance(reg, dict) and reg


def test_get_role_tolerates_separators():
    assert roles.get_role("03") is not None
    assert roles.get_role("03-security-auditor") is not None
    assert roles.get_role("security-auditor") is not None


def test_prompt_is_the_markdown_body():
    prompt = roles.get_role_prompt("03")
    assert len(prompt) > 200 and "security-auditor" in prompt.lower()


def test_route_returns_a_role():
    hit = roles.route("security")
    assert isinstance(hit, dict)
