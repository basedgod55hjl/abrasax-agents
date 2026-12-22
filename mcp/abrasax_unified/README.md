# ABRASAX Unified MCP server

A dependency-free MCP (Model Context Protocol) server that exposes the live
ABRASAX unified stack to agents over stdio JSON-RPC 2.0.

It forwards to the HTTP bridge on `:8791` and falls back to the framed IPC
runtime on `:8790` for jobs, telemetry and health when the bridge is down.

```
agent  --stdio JSON-RPC-->  server.py  --HTTP-->  http_bridge.py :8791
                                   \--ABXU IPC-->  unified runtime :8790
```

## Registration

Add this block to your MCP client config (Claude Desktop, Jcode, Cursor,
Continue, or any client that reads `mcpServers`). Use an absolute path.

```json
{
  "mcpServers": {
    "abrasax-unified": {
      "command": "python",
      "args": [
        "C:\\ABRASAX\\MCP\\servers\\abrasax_unified\\server.py"
      ],
      "env": {
        "ABRASAX_BRIDGE_URL": "http://127.0.0.1:8791",
        "ABRASAX_RUNTIME_HOST": "127.0.0.1",
        "ABRASAX_RUNTIME_PORT": "8790",
        "ABRASAX_MCP_TIMEOUT": "15"
      }
    }
  }
}
```

If you run ABRASAX from a virtual environment, set `command` to that
interpreter, for example `"C:\\ABRASAX\\.venv\\Scripts\\python.exe"`.
Forward slashes in `args` work on Windows too.

`env` is optional: the defaults above are used when a variable is absent.

## Prerequisites

Start the stack first (from the repo root):

```bat
ABRASAX.cmd serve
```

That starts the runtime on `:8790`, the HTTP bridge on `:8791`, and the static
UI on `:8090`. The MCP server itself is started by the MCP client on demand.

## Tools

| Tool | Arguments | Returns |
|------|-----------|---------|
| `abrasax_health` | none | bridge `/api/health` result plus a framed-IPC `HELLO` probe of the runtime, with `ok` for the combined status |
| `abrasax_telemetry` | none | GPU (util, VRAM, temp, power, clocks) and CPU/RAM snapshot; bridge `/api/telemetry` first, local NVML fallback |
| `abrasax_job` | `name` (string, required), `args` (object), `timeout` (number) | job result from `POST /api/job`, direct IPC fallback; reports `via: "bridge" | "ipc"` |
| `abrasax_build` | `only` (string or string[]), `no_start` (bool), `timeout` (number) | full `CORE/unified/autobuild.py --json` report: `ok`, counts, per-step status |
| `abrasax_frame` | `timeout` (number) | latest RGB frame as an MCP `image` content item (base64 PNG) plus a small JSON summary |

Example `tools/call` for a job:

```json
{
  "jsonrpc": "2.0",
  "id": 7,
  "method": "tools/call",
  "params": {
    "name": "abrasax_job",
    "arguments": { "name": "math.phi_resonate", "args": { "n": 256, "device": "cpu" } }
  }
}
```

## Transport details

- Newline-delimited JSON-RPC 2.0 over stdin/stdout (MCP stdio transport).
- LSP-style `Content-Length` framing is also accepted, and replies use the
  same framing as the request.
- Handles `initialize`, `notifications/initialized`, `ping`, `tools/list`,
  `tools/call`, `resources/list`, `prompts/list`.
- stdout carries protocol traffic only; every log line goes to stderr.

## Manual smoke test

From the repo root, pipe a handshake into the server:

```bat
type BUILD\mcp-handshake.jsonl | python MCP\servers\abrasax_unified\server.py
```

Expected: one JSON line each for `initialize`, `tools/list`, and the
`abrasax_health` tool call. Errors are reported as JSON-RPC `error` objects or
as `isError: true` tool results, never as process crashes.

## Tool behaviour when the stack is down

| Tool | Bridge down | Runtime down |
|------|-------------|--------------|
| `abrasax_health` | reports `bridge_ok: false` | reports `runtime_ok: false`, `isError: true` only when both are down |
| `abrasax_telemetry` | local NVML snapshot | local NVML snapshot |
| `abrasax_job` | direct IPC attempt | tool result with `isError: true` and both error strings |
| `abrasax_build` | runs locally, independent of services | runs locally |
| `abrasax_frame` | `isError: true` with the HTTP error | `isError: true` with the HTTP error |

The server never kills or starts services; lifecycle belongs to
`ABRASAX.cmd serve` and `CORE/unified/autobuild.py`.
