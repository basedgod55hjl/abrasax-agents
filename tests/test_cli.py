"""The `abrasax-agents` entry point."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _env():
    e = os.environ.copy()
    e["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + e.get("PYTHONPATH", "")
    return e


def run(*args):
    return subprocess.run([sys.executable, "-m", "abrasax_agents", *args],
                          cwd=str(ROOT), capture_output=True, text=True, timeout=60, env=_env())


def test_version():
    p = run("--version")
    assert p.returncode == 0 and "abrasax-agents" in p.stdout


def test_roles_list_is_json():
    p = run("roles", "list")
    assert p.returncode == 0, p.stderr[-400:]
    data = json.loads(p.stdout)
    assert isinstance(data, list) and len(data) == 45


def test_roles_show_unknown_is_clean():
    p = run("roles", "show", "no-such-role")
    assert p.returncode == 2
    assert "unknown role" in p.stderr and "Traceback" not in p.stderr


def test_policy_json_reports_mode():
    p = run("policy", "--json")
    assert p.returncode == 0, p.stderr[-400:]
    state = json.loads(p.stdout)
    assert state["mode"] in ("auto", "local_first", "local_only")
    assert "paid_allowed" in state
