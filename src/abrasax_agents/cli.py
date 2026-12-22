"""Command line entry point: ``abrasax-agents`` / ``python -m abrasax_agents``."""
from __future__ import annotations

import argparse
import json
import sys


def _policy(argv: list[str]) -> int:
    from .hub import model_policy

    ap = argparse.ArgumentParser(prog="abrasax-agents policy",
                                 description="local-first LLM routing state")
    ap.add_argument("--json", action="store_true", help="machine-readable")
    ap.add_argument("--write", action="store_true", help="probe now and write the state file")
    a = ap.parse_args(argv)
    state = model_policy.snapshot(write_state=True) if a.write else model_policy.snapshot()
    if a.json or a.write:
        print(json.dumps(state, indent=2))
    else:
        local = ", ".join(f"{k}={'up' if v else 'down'}" for k, v in state["local"].items()) or "none"
        print(f"mode={state['mode']}  paid_allowed={state['paid_allowed']}  {local}")
    return 0


def _roles(argv: list[str]) -> int:
    from . import roles

    ap = argparse.ArgumentParser(prog="abrasax-agents roles")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    s = sub.add_parser("show")
    s.add_argument("role")
    r = sub.add_parser("route")
    r.add_argument("task")
    a = ap.parse_args(argv)
    if a.cmd == "list":
        print(json.dumps(roles.list_roles(), indent=2))
        return 0
    if a.cmd == "show":
        spec = roles.get_role(a.role)
        if not spec:
            print(json.dumps({"error": f"unknown role: {a.role}"}), file=sys.stderr)
            return 2
        print(json.dumps({"role": spec, "prompt": roles.get_role_prompt(spec["id"])}, indent=2))
        return 0
    hit = roles.route(a.task)
    if not hit:
        print(json.dumps({"error": f"no role matched: {a.task}"}), file=sys.stderr)
        return 1
    print(json.dumps(hit, indent=2))
    return 0


def _ask(argv: list[str]) -> int:
    from .hub import lmstudio

    ap = argparse.ArgumentParser(prog="abrasax-agents ask")
    ap.add_argument("prompt")
    ap.add_argument("--model", default="neo")
    a = ap.parse_args(argv)
    text = lmstudio.chat_completion([{"role": "user", "content": a.prompt}], model=a.model)
    if not text:
        print(json.dumps({"ok": False, "error": "no reply from local model endpoint"}), file=sys.stderr)
        return 1
    print(text)
    return 0


def _ipc(argv: list[str]) -> int:
    from .bus import ipc

    return ipc.main(argv)


USAGE = """usage: abrasax-agents <command> [options]

commands:
  policy [--json] [--write]   local-first LLM routing state
  roles list | show <role> | route <task>
  ask <prompt> [--model M]    one chat turn against local LM Studio
  ipc ping|send|serve ...     framed named-pipe IPC (see: python -m abrasax_agents.bus.ipc -h)

options:
  --version, -V               print the version
"""


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("--version", "-V"):
        from . import __version__
        print(f"abrasax-agents {__version__}")
        return 0
    if not argv:
        print(USAGE, end="")
        return 0
    if argv[0] in ("-h", "--help"):
        print(USAGE, end="")
        return 0
    cmd, rest = argv[0], argv[1:]
    handler = {"policy": _policy, "roles": _roles, "ask": _ask, "ipc": _ipc}.get(cmd)
    if handler is None:
        print(f"abrasax-agents: unknown command {cmd!r}\n\n{USAGE}", end="", file=sys.stderr)
        return 2
    return handler(rest)


if __name__ == "__main__":
    sys.exit(main())
