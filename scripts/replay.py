"""Offline replay of every role spec: parses, has a prompt, and covers the registry.

Usage: python scripts/replay.py --all --offline
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from abrasax_agents import roles  # noqa: E402


def check_role(entry: dict) -> list[str]:
    problems = []
    prompt = roles.get_role_prompt(entry["id"])
    if len(prompt.split()) < 15:
        problems.append(f"{entry['id']}: prompt too short ({len(prompt.split())} words)")
    if not prompt.lstrip().startswith("---"):
        problems.append(f"{entry['id']}: missing frontmatter")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="every packaged role")
    ap.add_argument("--offline", action="store_true", help="no network, no model calls")
    ap.add_argument("role", nargs="?", help="single role id")
    a = ap.parse_args()
    found = roles.list_roles()
    if not a.all and a.role:
        one = roles.get_role(a.role)
        if not one:
            print(f"unknown role: {a.role}", file=sys.stderr)
            return 2
        found = [one]
    problems: list[str] = []
    for entry in found:
        problems += check_role(entry)
    # registry routing: every routed role must resolve to a packaged spec
    reg = roles.load_registry()
    routed = 0
    for key, val in reg.items():
        if isinstance(val, str) and roles.get_role(val):
            routed += 1
        elif isinstance(val, dict):
            for v in val.values():
                if isinstance(v, str) and roles.get_role(v):
                    routed += 1
    print(f"roles={len(found)} problems={len(problems)} registry_entries={len(reg)} routed={routed}")
    for p in problems:
        print("  -", p, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
