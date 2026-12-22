#!/usr/bin/env python3
"""Validate ABRASAX MCP server manifests and prove their launchers exist.

Checks, in order, for every MCP/servers/<name>/server.json:
  1. JSON parses and validates against MCP/servers/schema.json.
  2. The `command` resolves: absolute path must exist, bare name goes through
     shutil.which(). A leading `*.js` argument (the npx-cli.js pattern used by
     the OpenCode registration) must also exist.
  3. The backing package is present locally: npm packages are looked for in the
     npx cache (%LOCALAPPDATA%/npm-cache/_npx) and the global npm root, uv tools
     in %APPDATA%/uv/tools.

It never launches a server: no subprocess is spawned, no stdio handshake is
attempted. That keeps it safe to run inside the 30 s ops loop.

Exit codes: 0 all manifests OK, 1 at least one FAIL/schema error, 2 schema file
missing or unreadable.

Usage:
    python MCP/servers/verify_mcp.py [--json] [--servers DIR]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCHEMA_PATH = HERE / "schema.json"

# MCP data types -> python types for the mini validator
TYPE_MAP = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "null": type(None),
}


# --------------------------------------------------------------------------- #
# minimal JSON-Schema (draft-07 subset) validator
# --------------------------------------------------------------------------- #
def validate(instance, schema, path="$") -> list[str]:
    """Return a list of human-readable validation errors (empty == valid)."""
    errors: list[str] = []

    expected = schema.get("type")
    if expected:
        pytype = TYPE_MAP.get(expected)
        if pytype is None:
            errors.append(f"{path}: schema uses unknown type {expected!r}")
        elif not isinstance(instance, pytype) or (
            expected in ("integer", "number") and isinstance(instance, bool)
        ):
            errors.append(f"{path}: expected {expected}, got {type(instance).__name__}")
            return errors  # deeper checks are meaningless on a type mismatch

    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: {instance!r} not in {schema['enum']}")

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(f"{path}: shorter than minLength {schema['minLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            errors.append(f"{path}: {instance!r} does not match {schema['pattern']!r}")

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errors.append(f"{path}: fewer than {schema['minItems']} items")
        if schema.get("uniqueItems"):
            seen, dupes = set(), set()
            for item in instance:
                key = json.dumps(item, sort_keys=True) if isinstance(item, (dict, list)) else item
                if key in seen:
                    dupes.add(str(item))
                seen.add(key)
            if dupes:
                errors.append(f"{path}: duplicate items {sorted(dupes)}")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for i, item in enumerate(instance):
                errors += validate(item, item_schema, f"{path}[{i}]")

    if isinstance(instance, dict):
        for key in schema.get("required", []):
            if key not in instance:
                errors.append(f"{path}: missing required key {key!r}")
        props = schema.get("properties", {})
        for key, value in instance.items():
            if key in props:
                errors += validate(value, props[key], f"{path}.{key}")
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: unexpected key {key!r}")

    return errors


# --------------------------------------------------------------------------- #
# resolution helpers
# --------------------------------------------------------------------------- #
def npx_cache_roots() -> list[Path]:
    roots = []
    local = os.environ.get("LOCALAPPDATA")
    appdata = os.environ.get("APPDATA")
    if local:
        roots.append(Path(local) / "npm-cache" / "_npx")
    if appdata:
        roots.append(Path(appdata) / "npm-cache" / "_npx")
    roots.append(Path.home() / ".npm" / "_npx")
    return roots


def split_spec(entry: str) -> tuple[str, str | None]:
    """'@scope/pkg@1.2.3' -> ('@scope/pkg', '1.2.3'); '@scope/pkg' -> (pkg, None)."""
    if entry.startswith("@"):
        at = entry.rfind("@")
        if at > entry.find("/"):
            return entry[:at], entry[at + 1 :]
        return entry, None
    if "@" in entry:
        name, _, version = entry.partition("@")
        return name, version
    return entry, None


def find_npm_package(package: str) -> tuple[Path | None, str | None, str]:
    """Locate an installed npm package without touching the network."""
    for root in npx_cache_roots():
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            if not entry.is_dir():
                continue
            cache_meta = entry / "package.json"
            if not cache_meta.is_file():
                continue
            try:
                meta = json.loads(cache_meta.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            for spec in meta.get("_npx", {}).get("packages", []):
                name, _ = split_spec(spec)
                if name == package:
                    version = read_version(entry / "node_modules" / package / "package.json")
                    return entry, version, "npx-cache"
    appdata = os.environ.get("APPDATA")
    if appdata:
        gdir = Path(appdata) / "npm" / "node_modules" / package
        if gdir.is_dir():
            return gdir, read_version(gdir / "package.json"), "npm-global"
    # Project-local installs: a launcher inside a repo resolves from <repo>/node_modules.
    # ABRASAX_NODE_MODULES is a ';'-separated override; otherwise walk the manifest's own
    # directory upward and the integration root.
    candidates: list[Path] = []
    for raw in (os.environ.get("ABRASAX_NODE_MODULES") or "").split(";"):
        raw = raw.strip()
        if raw:
            candidates.append(Path(raw) / package)
    for base in _manifest_bases():
        for parent in [base, *base.parents]:
            candidates.append(parent / "node_modules" / package)
            if parent.name == "ABRASAX":
                break
    # The launcher usually lives beside its own node_modules; the manifest often
    # does not (e.g. MCP/servers/<name>/server.json launching ENGINE/.../server.js).
    for launcher in _launcher_bases():
        for parent in [launcher, *launcher.parents]:
            cand = parent / "node_modules" / package
            if cand.is_dir() and (cand / "package.json").is_file():
                return cand, read_version(cand / "package.json"), "local-node_modules"
    for cand in candidates:
        if cand.is_dir() and (cand / "package.json").is_file():
            return cand, read_version(cand / "package.json"), "local-node_modules"
    return None, None, "-"


# set by check_manifest() so find_npm_package() knows where to look
_CURRENT_MANIFEST: list[Path] = []


def _manifest_bases() -> list[Path]:
    return list(_CURRENT_MANIFEST)


_LAUNCHER_BASES: list[Path] = []


def _launcher_bases() -> list[Path]:
    return list(_LAUNCHER_BASES)


def read_version(pkg_json: Path) -> str | None:
    try:
        return json.loads(pkg_json.read_text(encoding="utf-8")).get("version")
    except (OSError, json.JSONDecodeError):
        return None


def resolve_command(command: str) -> tuple[str | None, str]:
    """Return (resolved_path, reason). resolved_path is None when not found."""
    p = Path(command)
    if p.is_absolute() or p.drive:
        return (str(p), "exists") if p.is_file() else (None, "absolute path missing")
    found = shutil.which(command)
    return (found, "on PATH") if found else (None, "not on PATH")


def missing_js_launcher(args: list[str]) -> str | None:
    """The npx-cli.js pattern: a bare absolute .js file as first argument."""
    if not args:
        return None
    first = Path(args[0])
    if first.suffix.lower() in (".js", ".mjs", ".cjs") and (first.is_absolute() or first.drive):
        if not first.is_file():
            return f"{first} (npx launcher) missing"
    return None


# --------------------------------------------------------------------------- #
# per-manifest verification
# --------------------------------------------------------------------------- #
def check_manifest(path: Path, schema: dict) -> dict:
    _CURRENT_MANIFEST[:] = [path.parent]
    _LAUNCHER_BASES[:] = []
    try:
        _early = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(_early, dict):
            _early = {}
    except (OSError, json.JSONDecodeError):
        _early = {}
    try:
        command = _early.get("command")
        if isinstance(command, str) and (os.path.isabs(command) or (len(command) > 1 and command[1] == ":")):
            _LAUNCHER_BASES.append(Path(command).parent)
        for arg in _early.get("args") or []:
            if isinstance(arg, str) and arg.lower().endswith((".js", ".mjs", ".cjs", ".py")):
                p = Path(arg)
                if p.is_absolute() or (len(arg) > 1 and arg[1] == ":"):
                    _LAUNCHER_BASES.append(p.parent)
    except (OSError, ValueError, TypeError):
        pass
    row = {
        "server": path.parent.name,
        "file": str(path),
        "transport": "-",
        "command": "-",
        "pkg": "-",
        "cached": "-",
        "tools": "-",
        "clients": "-",
        "status": "FAIL",
        "detail": "",
        "schema_errors": [],
    }
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        row["schema_errors"] = [f"unreadable JSON: {exc}"]
        row["detail"] = "invalid JSON"
        return row

    row["schema_errors"] = validate(doc, schema)
    row["transport"] = doc.get("transport", "-")
    row["command"] = doc.get("command", "-")
    source = doc.get("source") or {}
    row["pkg"] = source.get("package", "-")
    clients = doc.get("clients") or []
    row["clients"] = ",".join(clients) if clients else "-"
    tools = doc.get("tools") or []
    groups = doc.get("tool_groups") or []
    if tools or groups:
        row["tools"] = str(len(tools)) + (f"+{len(groups)}g" if groups else "")

    resolved, why = resolve_command(row["command"])
    problems = []
    if resolved is None:
        problems.append(f"command {row['command']!r}: {why}")
    js_problem = missing_js_launcher(doc.get("args") or [])
    if js_problem:
        problems.append(js_problem)

    stype = source.get("type")
    if stype == "npm" and row["pkg"] != "-":
        found, version, where = find_npm_package(row["pkg"])
        row["cached"] = version or ("yes" if found else "no")
        if found is None:
            problems.append(f"npm package {row['pkg']} not in npx cache or global root")
        elif where != "npx-cache":
            row["cached"] = f"{version} ({where})"
    elif stype == "uv-tool":
        tool_dir = Path(os.environ.get("APPDATA", "")) / "uv" / "tools" / row["pkg"]
        if tool_dir.is_dir():
            prefix = row["pkg"].replace("-", "_") + "-"
            ver = "yes"
            for dist in tool_dir.glob("Lib/site-packages/*.dist-info"):
                if dist.name.startswith(prefix):
                    ver = dist.name[len(prefix) : -len(".dist-info")]
                    break
            row["cached"] = ver
        else:
            problems.append(f"uv tool {row['pkg']} not installed under %APPDATA%/uv/tools")

    if row["schema_errors"]:
        row["status"] = "FAIL"
        row["detail"] = f"{len(row['schema_errors'])} schema error(s)"
    elif any("not in npx cache" in p or "not installed" in p for p in problems):
        row["status"] = "WARN"
        row["detail"] = "; ".join(problems)
    elif problems:
        row["status"] = "FAIL"
        row["detail"] = "; ".join(problems)
    else:
        row["status"] = "OK"
        row["detail"] = "command resolves; package present"

    return row


# --------------------------------------------------------------------------- #
# output
# --------------------------------------------------------------------------- #
def render_table(rows: list[dict]) -> str:
    headers = ["SERVER", "TRANSPORT", "COMMAND", "PKG", "CACHED", "TOOLS", "CLIENTS", "STATUS"]
    keys = ["server", "transport", "command", "pkg", "cached", "tools", "clients", "status"]

    def short(text: str, limit: int) -> str:
        return text if len(text) <= limit else "..." + text[-(limit - 3) :]

    limits = [20, 9, 34, 52, 18, 7, 14, 6]
    body = []
    for row in rows:
        body.append([short(str(row[k]), lim) for k, lim in zip(keys, limits)])

    widths = [max(len(h), *(len(r[i]) for r in body)) if body else len(h) for i, h in enumerate(headers)]
    sep = "+" + "+".join("-" * (w + 2) for w in widths) + "+"

    def line(cells):
        return "| " + " | ".join(c.ljust(w) for c, w in zip(cells, widths)) + " |"

    out = [sep, line(headers), sep]
    out += [line(r) for r in body]
    out.append(sep)
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description="Validate MCP server manifests (never launches servers).")
    ap.add_argument("--servers", default=str(HERE), help="directory holding <name>/server.json")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args()

    servers_dir = Path(args.servers)
    if not SCHEMA_PATH.is_file():
        print(f"FATAL: schema not found at {SCHEMA_PATH}", file=sys.stderr)
        return 2
    try:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"FATAL: cannot read schema: {exc}", file=sys.stderr)
        return 2

    files = sorted(p for p in servers_dir.glob("*/server.json") if p.is_file())
    if not files:
        print(f"FATAL: no */server.json under {servers_dir}", file=sys.stderr)
        return 2

    rows = [check_manifest(p, schema) for p in files]

    if args.json:
        print(json.dumps({"servers": rows}, indent=2))
    else:
        print(f"MCP servers: {len(rows)} manifests under {servers_dir}")
        print(f"Schema:      {SCHEMA_PATH}")
        print()
        print(render_table(rows))
        for row in rows:
            if row["schema_errors"]:
                print(f"\n[{row['server']}] schema errors in {row['file']}:")
                for err in row["schema_errors"]:
                    print(f"  - {err}")
        problems = [r for r in rows if r["status"] != "OK"]
        print()
        if problems:
            print("Needs attention:")
            for r in problems:
                print(f"  {r['status']:4} {r['server']:20} {r['detail']}")
        else:
            print("All manifests valid; every command and package resolves locally.")

    return 1 if any(r["status"] != "OK" for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
