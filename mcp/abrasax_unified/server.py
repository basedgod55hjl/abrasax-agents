#!/usr/bin/env python3
"""ABRASAX Unified MCP server (stdio JSON-RPC 2.0, no external SDK).

Exposes the live ABRASAX unified stack to MCP agents:

    abrasax_health     bridge health + runtime HELLO
    abrasax_telemetry  GPU/CPU telemetry snapshot
    abrasax_job        run a math/render job (name, args)
    abrasax_build      run CORE/unified/autobuild.py and return the report
    abrasax_frame      latest RGB frame as base64 PNG

Everything is forwarded to the HTTP bridge at ABRASAX_BRIDGE_URL
(default http://127.0.0.1:8791) with a direct TCP fallback for jobs,
telemetry and health when the bridge is down.

Transport: newline-delimited JSON (MCP stdio). LSP-style Content-Length
framing is also accepted and mirrored on the reply. All logging goes to
stderr; stdout carries protocol traffic only.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SERVER_NAME = "abrasax-unified"
VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"

ROOT = Path(__file__).resolve().parents[3]      # C:\ABRASAX
CORE = ROOT / "CORE"
AUTOBUILD = CORE / "unified" / "autobuild.py"
BRIDGE_URL = (os.environ.get("ABRASAX_BRIDGE_URL")
              or "http://127.0.0.1:8791").rstrip("/")
RUNTIME_HOST = os.environ.get("ABRASAX_RUNTIME_HOST", "127.0.0.1")
RUNTIME_PORT = int(os.environ.get("ABRASAX_RUNTIME_PORT", "8790"))
HTTP_TIMEOUT = float(os.environ.get("ABRASAX_MCP_TIMEOUT", "15"))

if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))


# ---------------------------------------------------------------------------
# Logging (stderr only)
# ---------------------------------------------------------------------------
def log(message: str) -> None:
    sys.stderr.write(f"[{SERVER_NAME}] {message}\n")
    sys.stderr.flush()


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------
class BridgeError(RuntimeError):
    pass


def _request(path: str, payload: dict[str, Any] | None = None,
             timeout: float = HTTP_TIMEOUT) -> tuple[bytes, str]:
    url = BRIDGE_URL + path
    data = None
    headers = {"Accept": "*/*"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read(), resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:500]
        raise BridgeError(f"{url} -> HTTP {exc.code}: {body}") from exc
    except Exception as exc:  # noqa: BLE001
        raise BridgeError(f"{url} -> {type(exc).__name__}: {exc}") from exc


def http_json(path: str, payload: dict[str, Any] | None = None,
              timeout: float = HTTP_TIMEOUT) -> Any:
    body, _ = _request(path, payload, timeout)
    text = body.decode("utf-8", "replace")
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001
        return {"raw": text[:2000]}


# ---------------------------------------------------------------------------
# Runtime fallbacks (framed IPC, no bridge required)
# ---------------------------------------------------------------------------
def _client(timeout: float = 10.0):
    from unified.client import Client  # noqa: PLC0415

    try:
        return Client(RUNTIME_HOST, RUNTIME_PORT, timeout=timeout)
    except TypeError:  # pragma: no cover - older signature
        return Client(RUNTIME_HOST, RUNTIME_PORT)


def runtime_probe(timeout: float = 3.0) -> dict[str, Any]:
    try:
        from unified.client import probe  # noqa: PLC0415

        result = probe(port=RUNTIME_PORT, host=RUNTIME_HOST, timeout=timeout)
        return result if isinstance(result, dict) else {"ok": bool(result)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def runtime_job(name: str, args: dict[str, Any],
                timeout: float = 120.0) -> Any:
    client = _client(timeout=timeout)
    try:
        client.hello(timeout=min(10.0, timeout))
        return client.job(name, args, timeout=timeout)
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


def telemetry_snapshot() -> dict[str, Any]:
    from unified import telemetry  # noqa: PLC0415

    out: dict[str, Any] = {"gpu": telemetry.snapshot()}
    try:
        out["cpu"] = telemetry.cpu_snapshot()
    except Exception as exc:  # noqa: BLE001
        out["cpu_error"] = f"{type(exc).__name__}: {exc}"
    return out


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------
def tool_health(args: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    out: dict[str, Any] = {"ts": time.time(), "bridge_url": BRIDGE_URL}
    errors: list[str] = []
    try:
        out["bridge"] = http_json("/api/health", timeout=min(HTTP_TIMEOUT, 10))
        out["bridge_ok"] = True
    except BridgeError as exc:
        out["bridge_ok"] = False
        errors.append(str(exc))
    runtime = runtime_probe()
    out["runtime"] = runtime
    out["runtime_ok"] = bool(runtime.get("ok"))
    out["ok"] = bool(out["bridge_ok"] or out["runtime_ok"])
    if errors:
        out["errors"] = errors
    return [text_content(json.dumps(out, indent=2, default=str))], not out["ok"]


def tool_telemetry(args: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    errors: list[str] = []
    try:
        data = http_json("/api/telemetry", timeout=min(HTTP_TIMEOUT, 10))
        if isinstance(data, dict) and ("gpu" in data or "raw" not in data):
            return [text_content(json.dumps(data, indent=2, default=str))], False
        errors.append("bridge telemetry unavailable")
    except BridgeError as exc:
        errors.append(str(exc))
    try:
        data = telemetry_snapshot()
        if errors:
            data["bridge_errors"] = errors
        return [text_content(json.dumps(data, indent=2, default=str))], False
    except Exception as exc:  # noqa: BLE001
        errors.append(f"local telemetry: {type(exc).__name__}: {exc}")
        return [text_content(json.dumps({"ok": False, "errors": errors},
                                        indent=2))], True


def tool_job(args: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    name = args.get("name")
    if not isinstance(name, str) or not name.strip():
        return [text_content(json.dumps(
            {"ok": False, "error": "name (string) is required"}))], True
    job_args = args.get("args") or {}
    if not isinstance(job_args, dict):
        return [text_content(json.dumps(
            {"ok": False, "error": "args must be a JSON object"}))], True
    timeout = float(args.get("timeout") or 120)
    payload = {"job": name, "args": job_args}
    started = time.perf_counter()
    try:
        result = http_json("/api/job", payload, timeout=timeout)
        out = {"ok": True, "job": name, "args": job_args, "result": result,
               "via": "bridge",
               "ms": round((time.perf_counter() - started) * 1000, 1)}
        return [text_content(json.dumps(out, indent=2, default=str))], False
    except BridgeError as bridge_exc:
        try:
            result = runtime_job(name, job_args, timeout=timeout)
            out = {"ok": True, "job": name, "args": job_args, "result": result,
                   "via": "ipc",
                   "ms": round((time.perf_counter() - started) * 1000, 1)}
            return [text_content(json.dumps(out, indent=2, default=str))], False
        except Exception as exc:  # noqa: BLE001
            out = {"ok": False, "job": name, "args": job_args,
                   "bridge_error": str(bridge_exc),
                   "ipc_error": f"{type(exc).__name__}: {exc}"}
            return [text_content(json.dumps(out, indent=2, default=str))], True


def tool_build(args: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    if not AUTOBUILD.is_file():
        return [text_content(json.dumps(
            {"ok": False, "error": f"{AUTOBUILD} not found"}))], True
    cmd = [sys.executable, str(AUTOBUILD), "--json"]
    only = args.get("only")
    if only:
        if isinstance(only, (list, tuple)):
            for value in only:
                cmd += ["--only", str(value)]
        else:
            cmd += ["--only", str(only)]
    if args.get("no_start"):
        cmd.append("--no-start")
    timeout = float(args.get("timeout") or 1800)
    try:
        cp = subprocess.run(
            cmd, cwd=str(ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired:
        return [text_content(json.dumps(
            {"ok": False, "error": f"build timed out after {timeout:g}s"}))], True
    except Exception as exc:  # noqa: BLE001
        return [text_content(json.dumps(
            {"ok": False, "error": f"{type(exc).__name__}: {exc}"}))], True

    try:
        report = json.loads(cp.stdout)
        report["exit_code"] = cp.returncode
        return ([text_content(json.dumps(report, indent=2, default=str))],
                not bool(report.get("ok")))
    except Exception:  # noqa: BLE001
        out = {
            "ok": False,
            "exit_code": cp.returncode,
            "stdout_tail": (cp.stdout or "")[-2000:],
            "stderr_tail": (cp.stderr or "")[-2000:],
        }
        return [text_content(json.dumps(out, indent=2))], True


def tool_frame(args: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    try:
        body, ctype = _request("/api/frame.png",
                               timeout=float(args.get("timeout") or 20))
    except BridgeError as exc:
        return [text_content(json.dumps(
            {"ok": False, "error": str(exc)}))], True
    if not body:
        return [text_content(json.dumps(
            {"ok": False, "error": "empty frame"}))], True
    mime = (ctype or "").split(";")[0].strip() or "image/png"
    if "image" not in mime:
        mime = "image/png"
    png = body[:8] == b"\x89PNG\r\n\x1a\n"
    content = [
        {"type": "image", "data": base64.b64encode(body).decode("ascii"),
         "mimeType": mime},
        text_content(json.dumps({"ok": True, "bytes": len(body), "mime": mime,
                                 "png": png, "base64_chars": len(body) * 4 // 3})),
    ]
    return content, False


def text_content(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------
TOOLS: list[dict[str, Any]] = [
    {
        "name": "abrasax_health",
        "description": "Health of the ABRASAX unified stack: HTTP bridge "
                       "/api/health plus a framed-IPC HELLO against the runtime.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "abrasax_telemetry",
        "description": "NVIDIA GPU and CPU telemetry snapshot (util, VRAM, "
                       "temperature, power, clocks, per-core CPU, RAM).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "abrasax_job",
        "description": "Run a unified runtime job (for example math.phi_resonate) "
                       "through the HTTP bridge, falling back to direct IPC.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Job name, e.g. math.phi_resonate"},
                "args": {"type": "object", "description": "Job arguments", "default": {}},
                "timeout": {"type": "number", "description": "Seconds (default 120)"},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "abrasax_build",
        "description": "Run CORE/unified/autobuild.py and return the JSON build "
                       "report (ok, counts, per-step status).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "only": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}},
                    ],
                    "description": "Run only these step(s)",
                },
                "no_start": {"type": "boolean", "description": "Never spawn services"},
                "timeout": {"type": "number", "description": "Seconds (default 1800)"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "abrasax_frame",
        "description": "Latest RGB frame from the runtime as a base64 PNG "
                       "(MCP image content item).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "timeout": {"type": "number", "description": "Seconds (default 20)"},
            },
            "additionalProperties": False,
        },
    },
]

HANDLERS = {
    "abrasax_health": tool_health,
    "abrasax_telemetry": tool_telemetry,
    "abrasax_job": tool_job,
    "abrasax_build": tool_build,
    "abrasax_frame": tool_frame,
}


# ---------------------------------------------------------------------------
# Transport: newline JSON or Content-Length framing
# ---------------------------------------------------------------------------
class Reader:
    def __init__(self, stream) -> None:
        self.stream = stream
        self.buf = b""

    def _read_more(self) -> bool:
        try:
            chunk = self.stream.read1(65536)      # buffered: whatever is ready
        except AttributeError:                     # pragma: no cover
            chunk = self.stream.read(4096)
        if not chunk:
            chunk = self.stream.read(1)            # raw stream fallback
        if not chunk:
            return False
        self.buf += chunk
        return True

    def next_message(self) -> tuple[dict[str, Any], bool] | None:
        """Return (message, content_length_framed) or None at EOF."""
        while True:
            # skip leading whitespace / blank lines
            self.buf = self.buf.lstrip(b" \t\r\n")
            if not self.buf:
                if not self._read_more():
                    return None
                continue

            if self.buf[:15].lower().startswith(b"content-length:"):
                while b"\r\n\r\n" not in self.buf:
                    if not self._read_more():
                        return None
                head, rest = self.buf.split(b"\r\n\r\n", 1)
                length = None
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        try:
                            length = int(line.split(b":", 1)[1].strip())
                        except Exception:  # noqa: BLE001
                            length = None
                if length is None:
                    self.buf = b""
                    return {"jsonrpc": "2.0", "method": "__framing_error__",
                            "id": None}, True
                while len(rest) < length:
                    if not self._read_more():
                        return None
                    rest = self.buf.split(b"\r\n\r\n", 1)[1]
                body = rest[:length]
                self.buf = rest[length:]
                try:
                    return json.loads(body.decode("utf-8")), True
                except Exception as exc:  # noqa: BLE001
                    log(f"bad JSON body: {exc}")
                    return {"jsonrpc": "2.0", "method": "__parse_error__",
                            "id": None}, True

            # newline-delimited JSON
            if b"\n" not in self.buf:
                if not self._read_more():
                    # EOF with trailing data
                    if self.buf.strip():
                        try:
                            msg = json.loads(self.buf.decode("utf-8"))
                            self.buf = b""
                            return msg, False
                        except Exception:  # noqa: BLE001
                            pass
                    return None
                continue
            line, self.buf = self.buf.split(b"\n", 1)
            if not line.strip():
                continue
            try:
                return json.loads(line.decode("utf-8")), False
            except Exception as exc:  # noqa: BLE001
                log(f"bad JSON line: {exc}")
                return {"jsonrpc": "2.0", "method": "__parse_error__",
                        "id": None}, False


def write_message(obj: dict[str, Any], framed: bool) -> None:
    data = json.dumps(obj, separators=(",", ":"), default=str).encode("utf-8")
    out = sys.stdout.buffer
    if framed:
        out.write(b"Content-Length: " + str(len(data)).encode() + b"\r\n\r\n" + data)
    else:
        out.write(data + b"\n")
    out.flush()


def error(id_value: Any, code: int, message: str,
          data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": id_value, "error": err}


def result(id_value: Any, value: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_value, "result": value}


# ---------------------------------------------------------------------------
# Request handling
# ---------------------------------------------------------------------------
def handle_initialize(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "version": VERSION},
        "instructions": (
            "ABRASAX unified stack. abrasax_health for liveness, "
            "abrasax_telemetry for GPU/CPU state, abrasax_job to run math or "
            "render jobs, abrasax_build to run the full autobuild, "
            "abrasax_frame for the latest RGB frame."
        ),
    }


def handle_tools_call(params: dict[str, Any]) -> tuple[Any, bool]:
    name = params.get("name")
    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    handler = HANDLERS.get(str(name))
    if handler is None:
        raise KeyError(f"unknown tool: {name}")
    content, is_error = handler(arguments)
    return {
        "content": content,
        "isError": bool(is_error),
    }, is_error


def dispatch(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    id_value = message.get("id", None)
    params = message.get("params") or {}
    is_notification = "id" not in message

    if method == "__parse_error__":
        return error(None, -32700, "Parse error")
    if method == "__framing_error__":
        return error(None, -32700, "Invalid Content-Length framing")

    try:
        if method == "initialize":
            return result(id_value, handle_initialize(params if isinstance(params, dict) else {}))
        if method in ("notifications/initialized", "initialized",
                      "notifications/cancelled"):
            return None
        if method == "ping":
            return result(id_value, {})
        if method == "tools/list":
            return result(id_value, {"tools": TOOLS})
        if method == "tools/call":
            payload, _ = handle_tools_call(params if isinstance(params, dict) else {})
            return result(id_value, payload)
        if method in ("resources/list", "prompts/list"):
            key = "resources" if method == "resources/list" else "prompts"
            return result(id_value, {key: []})
        if method is None:
            if is_notification:
                return None
            return error(id_value, -32600, "Invalid Request")
        if is_notification:
            log(f"unhandled notification: {method}")
            return None
        return error(id_value, -32601, f"Method not found: {method}")
    except KeyError as exc:
        return error(id_value, -32602, str(exc))
    except ValueError as exc:
        return error(id_value, -32602, str(exc))
    except Exception as exc:  # noqa: BLE001
        log("dispatch error:\n" + traceback.format_exc())
        return error(id_value, -32603, f"Internal error: {type(exc).__name__}: {exc}")


def main() -> int:
    log(f"starting {SERVER_NAME} {VERSION} bridge={BRIDGE_URL} "
        f"runtime={RUNTIME_HOST}:{RUNTIME_PORT}")
    reader = Reader(sys.stdin.buffer)
    framed_reply = False
    while True:
        try:
            item = reader.next_message()
        except KeyboardInterrupt:
            break
        except Exception as exc:  # noqa: BLE001
            log(f"reader error: {type(exc).__name__}: {exc}")
            break
        if item is None:
            break
        message, framed = item
        framed_reply = framed
        if not isinstance(message, dict):
            write_message(error(None, -32600, "Invalid Request"), framed_reply)
            continue
        response = dispatch(message)
        if response is None:
            continue
        try:
            write_message(response, framed_reply)
        except BrokenPipeError:
            break
        except Exception as exc:  # noqa: BLE001
            log(f"write error: {type(exc).__name__}: {exc}")
            break
    log("stdin closed, exiting")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
