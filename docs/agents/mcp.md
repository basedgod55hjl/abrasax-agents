# MCP bridge

This repo ships the MCP stdio servers under `mcp/`. Their README is reproduced below.

# MCP servers — ABRASAX manifest registry

One directory per Model Context Protocol server that this host actually runs or
has registered, plus a validator that proves the launcher and package are present
without ever starting the server.

```
MCP/servers/
  schema.json            # draft-07 subset every manifest must satisfy
  verify_mcp.py          # validator + table (no subprocess, no stdio handshake)
  context7/server.json
  memory/server.json
  sequential-thinking/server.json
  pdf/server.json
  playwright/server.json
  notebooklm/server.json
```

Each `server.json` records: `name`, one-line `purpose`, `transport`, `command`,
`args`, `env_keys` (names only — never values), `capabilities`, `tools`,
`source` (npm package / uv tool + version), the clients that register it, and
where that registration lives.

## Verify

```bash
cd /c/ABRASAX
./PYTHON/.venv_gui/Scripts/python.exe MCP/servers/verify_mcp.py
./PYTHON/.venv_gui/Scripts/python.exe MCP/servers/verify_mcp.py --json
```

Exit codes: `0` all OK, `1` any FAIL or schema error, `2` schema missing.
`WARN` means the command exists but the backing package is not cached locally —
the first launch would need the network.

What it checks:

1. **Schema** — every field against `schema.json` (required keys, enums, types,
   `env_keys` pattern `^[A-Z][A-Z0-9_]*$`, no unknown keys).
2. **Command** — absolute paths are `os.path.isfile()`; bare names go through
   `shutil.which()`. A leading absolute `*.js` argument (the `npx-cli.js` launch
   pattern) must also exist.
3. **Package** — npm packages are searched in `%LOCALAPPDATA%/npm-cache/_npx`
   (reading each cache entry's `_npx.packages`) and in the global npm root; uv
   tools are checked under `%APPDATA%/uv/tools/<package>` with the version taken
   from the installed `.dist-info`.

It deliberately does **not** spawn anything: no `subprocess`, no JSON-RPC
`initialize`, so it is safe to run from the 30 s ops loop.

## How a client consumes these

MCP clients all take the same three pieces — command, args, env — and differ only
in where they store them.

| Client | Config location | Shape |
|---|---|---|
| Hermes | `%LOCALAPPDATA%/hermes/config.yaml` → `mcp_servers:` | `command` + `args` + `env` map |
| Claude Code | `~/.claude.json` (per-project `mcpServers`) or `claude mcp add` | `mcpServers` map |
| opencode | `~/.config/opencode/opencode.json` → `mcp` | `type: local`, `command` **array** |
| Codex | `~/.codex/config.toml` → `[mcp_servers.<name>]` | TOML `command` / `args` |

### Generic `mcpServers` block (copy-paste)

This is the Claude-Code/`mcpServers` shape. Paths match the manifests verbatim;
`C:/` forward slashes work in JSON on Windows.

```json
{
  "mcpServers": {
    "context7": {
      "command": "C:/Program Files/nodejs/node.exe",
      "args": [
        "C:/Program Files/nodejs/node_modules/npm/bin/npx-cli.js",
        "-y",
        "@upstash/context7-mcp"
      ],
      "env": {}
    },
    "memory": {
      "command": "C:/Program Files/nodejs/node.exe",
      "args": [
        "C:/Program Files/nodejs/node_modules/npm/bin/npx-cli.js",
        "-y",
        "@modelcontextprotocol/server-memory"
      ],
      "env": { "MEMORY_FILE_PATH": "C:/ABRASAX/DATA/mcp-memory.json" }
    },
    "sequential-thinking": {
      "command": "C:/Program Files/nodejs/node.exe",
      "args": [
        "C:/Program Files/nodejs/node_modules/npm/bin/npx-cli.js",
        "-y",
        "@modelcontextprotocol/server-sequential-thinking"
      ],
      "env": {}
    },
    "pdf": {
      "command": "C:/Program Files/nodejs/node.exe",
      "args": [
        "C:/Program Files/nodejs/node_modules/npm/bin/npx-cli.js",
        "-y",
        "@modelcontextprotocol/server-pdf",
        "--stdio"
      ],
      "env": {}
    },
    "playwright": {
      "command": "C:/Program Files/nodejs/node.exe",
      "args": [
        "C:/Program Files/nodejs/node_modules/npm/bin/npx-cli.js",
        "-y",
        "@playwright/mcp"
      ],
      "env": {}
    },
    "notebooklm": {
      "command": "C:/Users/sirch/.local/bin/notebooklm-mcp.exe",
      "args": [],
      "env": { "NOTEBOOKLM_HL": "en" }
    }
  }
}
```

`env` here shows only the keys a manifest declares; supply your own values.
Only `MEMORY_FILE_PATH` and `NOTEBOOKLM_HL` have safe non-secret defaults —
everything else (`CONTEXT7_API_KEY`, `NOTEBOOKLM_COOKIES`, `NLM_AUTH_STORAGE`)
must come from the environment, never from a committed file.

**Portable variant.** `npx` is on `PATH`, so `"command": "npx"` with
`"args": ["-y", "<package>"]` behaves identically and is what most docs show.
The manifests use the explicit `node.exe` + `npx-cli.js` form because that is how
opencode is actually configured on this host, and because it survives `PATH`
changes in scheduled tasks.

### opencode (array form)

```json
{
  "mcp": {
    "context7": {
      "type": "local",
      "command": ["C:/Program Files/nodejs/node.exe", "C:/Program Files/nodejs/node_modules/npm/bin/npx-cli.js", "-y", "@upstash/context7-mcp"],
      "enabled": true
    }
  }
}
```

### Hermes (YAML form)

```yaml
mcp_servers:
  notebooklm:
    command: C:/Users/sirch/.local/bin/notebooklm-mcp.exe
    env:
      NOTEBOOKLM_HL: en
    connect_timeout: 90.0
    enabled: true
```

Hermes exposes every discovered tool as `mcp__<server>__<tool>`.

## Rules for adding a server

1. Copy the real command line from a live process (`Get-CimInstance Win32_Process`)
   or from the client config that launches it — never from a README.
2. Record the version you verified, not `latest`.
3. `env_keys` holds names only. If a key needs a value, it belongs in `.env` or
   the client config, not here.
4. Run `verify_mcp.py`; a manifest that is not `OK` is a claim, not a fact.
