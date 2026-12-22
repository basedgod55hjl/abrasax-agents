# IPC

`abrasax_agents.bus.ipc` is a bounded request/reply bridge over a Windows named pipe (`AF_PIPE`), stdout fallback is JSON only.

- Transport: `IpcServer(pipe).start()` / `send(message, pipe=...)`; default pipe name from `ipc.DEFAULT_PIPE`.
- Framing: `wire.py` writes a length-prefixed frame; JSON always works, msgpack is used when `msgpack` is installed.
- Schema: `schema.py` conforms a request against a declared field spec before the handler runs.
- CLI: `python -m abrasax_agents.bus.ipc ping|serve|send ...` (same contract and exit codes as `abrasax-agents ipc ...`).
- Errors are JSON on stderr, never tracebacks; the pipe is a local trust boundary (token option for shared boxes).

Linux/macOS: the named-pipe layer is Windows-only; the wire codec and schema are pure Python and portable.
Tests for the live pipe live in `tests/ecosystem/test_ipc_bus.py`.
