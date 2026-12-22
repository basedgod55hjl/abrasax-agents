"""Named-pipe IPC bridge (Windows AF_PIPE) — a bounded JSON request/reply bus.

`IpcServer` accepts many short-lived clients, routes each message through a
handler and replies. `send()` is the client side.

Wire format
-----------
One length-prefixed document per message (``Connection.send_bytes`` /
``recv_bytes``), in one of two codecs (see :mod:`abrasax_agents.bus.wire`):

  * MessagePack — a frame starting with ``0xC1``. Default for new peers.
  * UTF-8 JSON — any other first byte. Every peer spoke this before the binary
    codec existed, and it is still what a JSON-only peer gets back.

Text frames are read tolerantly about framing artefacts (UTF-8 BOM, UTF-16 with
a BOM, trailing NUL padding — see :func:`abrasax_agents.bus.wire._json_text`), so a frame
from a legacy writer is delivered instead of refused. A frame the binary codec
cannot describe faithfully is refused at the sender, never shipped as a frame
the peer cannot read.

The codec is detected **per frame**, so a JSON client and a binary client can
share one pipe and each gets replies in the codec it sent. Nothing has to be
configured to match: an old peer keeps working, and a new client that finds an
old server (one that answers "not a JSON message") retries once in JSON and
remembers that pipe for the life of the process. That retry is safe because
the refusal happens before the handler runs, so the message was not delivered.

Frames are capped at ``max_message_bytes`` and refused *before* the body is
read, so a rogue or buggy client cannot make the server allocate a buffer of
the size it claims.

This used to be ``Connection.send`` / ``recv``, which pickles the payload: any
local process able to open the pipe could hand the server an arbitrary object
graph and have it executed during unpickling. Neither codec now executes
anything: JSON has no reduce hook, and MessagePack's decoder is data-only, with
``ext_hook`` used solely to rebuild the numpy-array extension this package
defines.

Trust boundary
--------------
The pipe is local-only and, on Windows, inherits the creating user's default
DACL. That is still a boundary worth naming: set ``ABRASAX_IPC_TOKEN`` (or pass
``token=``) and every request must carry it, so unrelated tooling cannot drive
the handler by mistake. The token is compared with ``hmac.compare_digest`` and
never handed to the handler.

Schema conformance
------------------
A decoded frame is bytes that parsed; it is not yet a request. Every document
is held to a :class:`abrasax_agents.bus.schema.RequestSchema` before the handler runs
(``schema=``; default :data:`REQUEST_ENVELOPE`). A deviation — an ``op`` that is
not a string, an integer key MessagePack carried but JSON could not, a document
past the size/nesting bounds — is answered with ``{"ok": false, "code":
"schema_error", "deviations": [...]}`` naming the JSON path, and the connection
**stays open** so the peer can correct the request and retry. Counted in
``IpcServer.schema_rejections``, with the last refusal in
``last_schema_error``: a refused request must never look like a dead bus.

The frame-level and document-level failures are deliberately different: a bad
frame ends the connection (nothing after it can be trusted), a bad document
does not (the transport is fine, the request is not). A handler reply the codec
cannot frame is answered with ``{"ok": false, "error": "handler reply could not
be framed: ..."}`` and the connection stays open: the fault is the server's, and
a client that got a silent EOF instead reported the bus as down.

Timeouts and retries
--------------------
An operation that has started can block for as long as the peer allows:
``Connection`` has no ``settimeout``, and on Windows ``send_bytes`` /
``recv_bytes`` run as *overlapped* I/O whose completion cannot be interrupted
from the calling thread. So every op that could stall is armed with a deadline
(:func:`_bounded`), and on expiry the connection is closed — which completes
the pending operation with ``ERROR_OPERATION_ABORTED`` (measured on this box: a
blocked 8 MiB reply unwound 32 ms after its peer was closed). The connection is
finished either way, so closing it is the outcome the peer had already chosen.

The client (:func:`send`) also retries a frame that *provably was not
delivered*: a failed connect, or a failed write — a message-mode pipe delivers
a message whole or not at all, so a write that raised never reached a handler.
It does **not** retry a timed-out reply wait: the handler may have run, and a
second attempt would deliver the request twice. ``retries`` is therefore not a
blanket "try again N times": a retry that can duplicate a request is worse than
the failure it hides.

Limits (all measured, all configurable per server)
--------------------------------------------------
  * frames: ``max_message_bytes`` (1 MiB). A bigger frame is refused at its
    length header, so the body is never read or allocated.
  * nesting: ``json.loads`` and ``json.dumps`` walk nested containers
    recursively, so a deeply nested document raises RecursionError - which is
    not a ValueError. Both directions normalise it to ``IpcError``: the frame is
    refused with a reply, instead of the handler thread dying and the client
    seeing a silent EOF.
  * concurrency: ``max_connections`` (32). A connection beyond that is refused
    with ``{"ok": false}`` instead of queuing or spawning another thread.
  * idleness: ``idle_timeout`` (30 s). A connection that sends nothing is
    closed, so a client that connects and stalls cannot pin a worker.
  * stalls: a write that cannot complete within ``send_timeout`` (30 s, set per
    server) or a frame read that outruns ``recv_timeout`` (default
    ``idle_timeout``) is abandoned: the connection is closed, the worker slot
    is released, and the event is counted in ``transport_timeouts``. A client
    call bounds the same write with ``send_timeout`` and retries an undelivered
    frame ``retries`` times (2 by default) with a bounded exponential backoff.
  * shutdown: ``stop()`` wakes a blocked ``accept()`` with a real connection
    and joins the loop; closing the listener underneath it does not cancel the
    pending ConnectNamedPipe on Windows, which is why the old stop() could leave
    the thread parked and the pipe claimed.

CLI: python -m abrasax_agents.bus.ipc serve | python -m abrasax_agents.bus.ipc ping
     abrasax-agents ipc serve | abrasax-agents ipc ping     (same contract, exit codes included)
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable

try:  # normal import: this package, imported as `abrasax_agents.bus.ipc`
    from .wire import (
        CODEC_AUTO, CODEC_BINARY, CODEC_JSON, CODECS, WireError,
        decode as _wire_decode, encode as _wire_encode, frame_codec,
    )
    from .schema import Field, RequestSchema, SchemaError, conform as _conform_document
except ImportError:  # imported as a bare top-level module (sys.path scripts)
    from wire import (  # type: ignore[no-redef]
        CODEC_AUTO, CODEC_BINARY, CODEC_JSON, CODECS, WireError,
        decode as _wire_decode, encode as _wire_encode, frame_codec,
    )
    from schema import (  # type: ignore[no-redef]
        Field, RequestSchema, SchemaError, conform as _conform_document,
    )

__all__ = [
    "DEFAULT_PIPE", "MAX_MESSAGE_BYTES", "DEFAULT_MAX_CONNECTIONS",
    "DEFAULT_IDLE_TIMEOUT", "DEFAULT_SEND_TIMEOUT", "DEFAULT_RECV_TIMEOUT",
    "DEFAULT_RETRIES", "DEFAULT_RETRY_BACKOFF", "MAX_RETRY_BACKOFF",
    "CODEC_AUTO", "CODEC_BINARY", "CODEC_JSON",
    "REQUEST_ENVELOPE", "IpcError", "IpcTimeout", "IpcServer", "send",
    "server_address", "main",
]

#: The schema every request document is held to before a handler sees it.
#: Deliberately lenient: it declares nothing as required (handlers differ) and
#: keeps undeclared keys, so it cannot refuse a request that used to work. What
#: it does enforce is the part no handler should have to: ``op`` — when present
#: — is a bounded string, keys are non-empty strings (MessagePack can carry int
#: keys, JSON cannot), and the document is inside sane size/nesting bounds.
#: A server that knows its request format passes its own
#: :class:`abrasax_agents.bus.schema.RequestSchema` and gets every declared field checked.
REQUEST_ENVELOPE = RequestSchema(
    name="request envelope",
    fields=(Field("op", "str", max_length=64),),
    unknown="report",
    max_keys=256,
    max_key_chars=256,
    max_nodes=65536,
    max_depth=64,
)

#: Pipes whose server answered in JSON-only terms; `send` stops trying binary
#: against them. Populated on the first refusal, per process.
_JSON_ONLY_PIPES: set[str] = set()

DEFAULT_PIPE = r"\\.\pipe\abrasax-ipc"
#: Largest frame either side will read. Anything bigger is refused unread.
MAX_MESSAGE_BYTES = 1 << 20
#: Concurrent handler threads. A connection beyond this is refused, not queued.
DEFAULT_MAX_CONNECTIONS = 32
#: A connection that sends nothing for this long is closed, so an idle client
#: cannot pin a handler thread forever.
DEFAULT_IDLE_TIMEOUT = 30.0
#: Longest a server reply may take to be written to one peer before the
#: connection is abandoned. A peer that stopped reading must not pin a worker.
DEFAULT_SEND_TIMEOUT = 30.0
#: Longest a server waits for the rest of a frame *after* ``poll()`` reported
#: bytes. ``None`` means "the same as the server's idle_timeout".
DEFAULT_RECV_TIMEOUT: float | None = None
#: Extra attempts :func:`send` makes when a frame provably was not delivered
#: (a refused connect, or a write that raised). Never used after a reply wait
#: timed out, because the handler may already have run.
DEFAULT_RETRIES = 2
#: Base of the retry backoff, in seconds: 50 ms, 100 ms, 200 ms, ...
DEFAULT_RETRY_BACKOFF = 0.05
#: Ceiling for one retry interval, so a large ``retries`` cannot stall a caller.
MAX_RETRY_BACKOFF = 1.0
#: How long stop() waits for the accept loop to unwind.
STOP_TIMEOUT = 3.0


class IpcError(RuntimeError):
    """The bus could not start, or a message could not be framed or sent."""


class IpcTimeout(IpcError):
    """An operation outstayed its deadline and the connection was abandoned."""


logger = logging.getLogger("abrasax_agents.bus.ipc")


def server_address(name="abrasax-ipc"):
    """Full pipe path for a bare name (``"abrasax-ipc"`` -> ``\\\\.\\pipe\\abrasax-ipc``)."""
    return rf"\\.\pipe\{name}"


def _normalise(address: str) -> str:
    """Accept either a bare pipe name or a full ``\\\\.\\pipe\\...`` path."""
    if not isinstance(address, str) or not address:
        raise IpcError(f"pipe address must be a non-empty string, not {address!r}")
    if os.name == "nt":
        return address if address.startswith("\\\\") else server_address(address)
    return address


def _token(token: str | None = None) -> str | None:
    return token if token is not None else (os.environ.get("ABRASAX_IPC_TOKEN") or None)


@contextmanager
def _bounded(conn, seconds: float | None, what: str):
    """Give one in-flight connection op a deadline; raise :class:`IpcTimeout`.

    ``multiprocessing.Connection`` has no ``settimeout``: an idle *wait* can be
    bounded with ``poll(timeout)``, but an operation already inside the OS
    cannot. On Windows both directions run as overlapped I/O, and closing the
    handle from another thread completes the pending op with
    ``ERROR_OPERATION_ABORTED`` — measured on this box, a blocked 8 MiB reply
    unwound 32 ms after its connection was closed from a watchdog thread. So
    closing is the cancellation: there is no gentler one, and a peer that
    cannot take (or finish) a frame in time has already ended this connection.

    Arming is cheap on purpose: deadlines share :data:`_DEADLINES`, one scanner
    thread. A ``threading.Timer`` per operation was measured at 1.2 ms per call
    on this box — more than the whole bus round-trip — because each one spawns
    an OS thread, so a high-throughput caller cannot afford one per frame.

    A race in the last microseconds (the op completes exactly as the scanner
    fires) can report a timeout for a call that had just succeeded; it is
    treated as a timeout rather than risk using a connection the scanner closed
    underneath us.
    """
    if seconds is None:
        yield
        return
    state = {"fired": False}
    token = _DEADLINES.arm(conn, float(seconds), state)
    try:
        yield
    except (OSError, EOFError, ValueError) as exc:
        if state["fired"]:
            raise IpcTimeout(f"{what} exceeded {seconds}s") from exc
        raise
    finally:
        _DEADLINES.cancel(token)
    if state["fired"]:
        raise IpcTimeout(f"{what} exceeded {seconds}s")


class _DeadlineScanner:
    """One daemon thread that closes connections whose operation ran too long.

    Entries are reaped on a 20 ms tick, which is far below the smallest timeout
    this module ships with and costs one dict scan. The thread exits when it has
    nothing to watch, so a process that never arms a deadline never pays for it.
    """

    #: How often due entries are reaped. Coarser than any configured timeout.
    TICK = 0.02

    def __init__(self):
        self._lock = threading.Lock()
        self._entries: dict[int, tuple[float, Any, dict]] = {}
        self._next = 0
        self._thread: threading.Thread | None = None

    def arm(self, conn, seconds: float, state: dict) -> int:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, daemon=True, name="abrasax-ipc-deadlines")
                self._thread.start()
            self._next += 1
            token = self._next
            self._entries[token] = (time.monotonic() + seconds, conn, state)
            return token

    def cancel(self, token: int) -> None:
        with self._lock:
            self._entries.pop(token, None)

    def _run(self) -> None:
        while True:
            due = []
            with self._lock:
                if not self._entries:
                    self._thread = None
                    return
                now = time.monotonic()
                for token, (when, conn, state) in list(self._entries.items()):
                    if when <= now:
                        del self._entries[token]
                        # the flag is set under the lock: a caller that
                        # cancels after this point must see the timeout
                        state["fired"] = True
                        due.append(conn)
            for conn in due:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001 - aborting is best effort
                    pass
            time.sleep(self.TICK)


#: Shared by every :func:`_bounded` in this process.
_DEADLINES = _DeadlineScanner()


def _encode(msg: Any, max_bytes: int = MAX_MESSAGE_BYTES,
            codec: str = CODEC_AUTO) -> bytes:
    """Frame one document. Every codec failure becomes :class:`IpcError`."""
    try:
        return _wire_encode(msg, codec=codec, max_bytes=max_bytes)
    except WireError as exc:
        raise IpcError(str(exc)) from exc


def _decode(raw: bytes) -> Any:
    """Parse one wire frame. Every parse failure becomes :class:`IpcError`.

    The frame says which codec it is (see :mod:`abrasax_agents.bus.wire`), so this accepts
    both a MessagePack frame and the UTF-8 JSON document every older peer
    sends. ``ValueError`` covers malformed JSON, ``UnicodeDecodeError`` a frame
    that is not UTF-8. ``RecursionError`` is the one the original
    ``except ValueError`` guard missed: ``json.loads`` walks arrays and objects
    recursively, so a 4 KB frame of ``[[[[...`` (2000 levels, far inside
    ``max_message_bytes``) exhausted the stack, killed the handler thread with
    a traceback and left the client with a silent EOF instead of the refusal
    the wire contract promises. The wire codec normalises all of them.
    """
    try:
        return _wire_decode(raw)
    except WireError as exc:
        raise IpcError(str(exc)) from exc


def _connect(address: str):
    from multiprocessing.connection import Client
    try:
        return Client(address, family="AF_PIPE")
    except ValueError:
        return Client(address)


class IpcServer:
    def __init__(self, pipe: str = DEFAULT_PIPE, handler: Callable[[dict], Any] | None = None,
                 *, token: str | None = None,
                 max_connections: int = DEFAULT_MAX_CONNECTIONS,
                 idle_timeout: float = DEFAULT_IDLE_TIMEOUT,
                 max_message_bytes: int = MAX_MESSAGE_BYTES,
                 codec: str = CODEC_AUTO,
                 schema: Any = REQUEST_ENVELOPE,
                 send_timeout: float = DEFAULT_SEND_TIMEOUT,
                 recv_timeout: float | None = DEFAULT_RECV_TIMEOUT,
                 backlog: int = 64):
        self.pipe = _normalise(pipe)
        self.handler = handler or self._echo
        self.token = _token(token)
        if codec not in CODECS:
            raise IpcError(f"codec must be one of {CODECS}, not {codec!r}")
        #: ``auto`` (default) answers each peer in the codec it sent, so a
        #: JSON-only client keeps working with no configuration. Pinning a
        #: codec forces every reply — including the refusals sent before a frame
        #: is read — into it, which is what a fleet-wide rollout pins.
        self.codec = codec
        #: Conformance rule for request *documents* (see abrasax_agents.bus.schema).
        #: ``None`` disables the check; a RequestSchema declares the format; a
        #: callable validates one payload and raises SchemaError to refuse.
        if schema is not None and not callable(schema) \
                and not isinstance(schema, RequestSchema):
            raise IpcError(
                "schema must be a RequestSchema, a callable or None, "
                f"not {type(schema).__name__}")
        self.schema = schema
        #: Documents refused by the schema since start(). A deviant request is
        #: counted here instead of disappearing into a handler's traceback.
        self.schema_rejections = 0
        #: The last refusal text, for a health check or an operator ask.
        self.last_schema_error: str | None = None
        #: Repairs the schema made to the most recent accepted request
        #: (defaults substituted, undeclared keys kept or dropped).
        self.last_schema_diagnostics: dict = {}
        self.max_connections = max(1, int(max_connections))
        if idle_timeout is not None and float(idle_timeout) <= 0:
            raise IpcError(f"idle_timeout must be > 0, not {idle_timeout}")
        self.idle_timeout = float(idle_timeout)
        if int(max_message_bytes) <= 0:
            raise IpcError(f"max_message_bytes must be > 0, not {max_message_bytes}")
        self.max_message_bytes = int(max_message_bytes)
        if float(send_timeout) <= 0:
            raise IpcError(f"send_timeout must be > 0, not {send_timeout}")
        #: How long one reply may take to be written before this peer is
        #: abandoned. A client that stops reading mid-frame is exactly the
        #: dropped connection that used to pin a handler thread forever.
        self.send_timeout = float(send_timeout)
        if recv_timeout is not None and float(recv_timeout) <= 0:
            raise IpcError(f"recv_timeout must be > 0 or None, not {recv_timeout}")
        #: How long a frame may take to finish after poll() reported bytes.
        #: Atomic pipe messages make this a backstop on Windows; on a
        #: stream-shaped transport (AF_UNIX) it is the only bound there is.
        self.recv_timeout = (self.idle_timeout if recv_timeout is None
                             else float(recv_timeout))
        #: Connections abandoned because an op outstayed its deadline.
        self.transport_timeouts = 0
        #: Why the last one was abandoned, for a health check or an operator ask.
        self.last_transport_error: str | None = None
        self.backlog = max(1, int(backlog))
        self._listener = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._slots = threading.BoundedSemaphore(self.max_connections)
        self._error: str | None = None

    # -- lifecycle -----------------------------------------------------
    @staticmethod
    def _echo(msg):
        return {"ok": True, "echo": msg}

    @property
    def error(self) -> str | None:
        """Why the accept loop ended, if it ended by itself."""
        return self._error

    def start(self):
        """Create the pipe and start serving. Idempotent while running."""
        if self._thread is not None and self._thread.is_alive():
            return self
        from multiprocessing.connection import Listener
        try:
            try:
                self._listener = Listener(self.pipe, family="AF_PIPE",
                                          backlog=self.backlog)
            except ValueError:
                self._listener = Listener(self.pipe, backlog=self.backlog)
        except OSError as exc:
            # Windows reports "another server owns this pipe" as bare
            # PermissionError (WinError 5), which reads like a filesystem ACL
            # problem. Say what it means.
            raise IpcError(
                f"cannot own {self.pipe}: {exc}. Another server probably owns "
                f"this pipe; pick another --pipe or stop that one first"
            ) from exc
        self._stop.clear()
        self._error = None
        self._thread = threading.Thread(target=self._serve, daemon=True,
                                        name="abrasax-ipc")
        self._thread.start()
        return self

    def is_serving(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive()
                    and not self._stop.is_set())

    def stop(self, timeout: float = STOP_TIMEOUT) -> bool:
        """Stop accepting and release the pipe. Returns True if the loop ended.

        A blocked ``accept()`` is woken with a real connection instead of closing
        the listener underneath it: on Windows the pending ConnectNamedPipe is
        not cancelled by close(), so the old code left the thread parked on a
        dead handle forever.
        """
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            threading.Thread(target=self._wake, daemon=True,
                             name="abrasax-ipc-wake").start()
            thread.join(timeout)
        if self._listener is not None:
            try:
                self._listener.close()
            except Exception:  # noqa: BLE001 - closing twice is not an error
                pass
        return not (thread is not None and thread.is_alive())

    def _wake(self) -> None:
        try:
            _connect(self.pipe).close()
        except Exception:  # noqa: BLE001 - waking is best effort
            pass

    # -- serving -------------------------------------------------------
    def _serve(self):
        try:
            while not self._stop.is_set():
                try:
                    conn = self._listener.accept()
                except (OSError, EOFError) as exc:
                    if not self._stop.is_set():
                        self._error = f"accept failed: {type(exc).__name__}: {exc}"
                    break
                if self._stop.is_set():
                    conn.close()
                    break
                if not self._slots.acquire(blocking=False):
                    # Refuse off the accept loop: closing a Windows pipe while
                    # the peer has not read yet discards the buffered frame
                    # (measured: clients got BrokenPipeError instead of the
                    # refusal), so the sender lingers until the peer hangs up.
                    threading.Thread(
                        target=self._refuse, args=(
                            conn, f"too many connections "
                                  f"(max {self.max_connections})"),
                        daemon=True, name="abrasax-ipc-refuse").start()
                    continue
                threading.Thread(target=self._handle, args=(conn,), daemon=True,
                                 name="abrasax-ipc-conn").start()
        finally:
            # the loop ending for any reason must be visible to is_serving()
            self._stop.set()
            try:
                self._listener.close()
            except Exception:  # noqa: BLE001
                pass

    def _refuse(self, conn, reason: str) -> None:
        """Send the refusal and let the peer read it before the handle closes.

        Closing a Windows pipe with unread data can discard it, which turned a
        clean "too many connections" into `BrokenPipeError` on the client. The
        wait is bounded so a silent peer cannot pin this thread.

        The refusal is sent before any frame is read, so this peer's codec is
        unknown: auto therefore refuses in JSON, the one codec every client —
        including one built before the binary codec existed — can parse. A
        server pinned to a codec refuses in that codec.
        """
        refusal_codec = (self.codec if self.codec != CODEC_AUTO else CODEC_JSON)
        try:
            with _bounded(conn, self.send_timeout, "refusal send"):
                conn.send_bytes(_encode({"ok": False, "error": reason},
                                        self.max_message_bytes,
                                        codec=refusal_codec))
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if conn.poll(0.05):      # peer sent more or hung up
                    break
        except IpcTimeout as exc:
            self._note_timeout(exc)
        except (OSError, IpcError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _note_timeout(self, exc: IpcTimeout) -> None:
        """Count an abandoned operation so a stall is visible, not silent.

        A dropped connection that leaves no trace in the server's own state is
        indistinguishable from a peer that never called, which is how a
        high-throughput transfer loses frames without anyone noticing.
        """
        self.transport_timeouts += 1
        self.last_transport_error = str(exc)
        logger.warning("transport timeout on %s: %s", self.pipe, exc)

    def _reply(self, conn, reply: Any, codec: str = CODEC_JSON) -> bool:
        """Send one reply. ``False`` only when this connection is finished.

        A reply the peer's codec cannot carry used to end the connection with
        nothing sent, so the client saw a silent EOF — which is exactly what a
        dead bus looks like, and it reported the handler's own fault as the
        server being down. The refusal is sent instead, in the codec the peer
        spoke, and the connection stays open: the frame stream is intact, so a
        request the handler *can* answer is still answerable on this pipe.
        """
        try:
            payload = _encode(reply, self.max_message_bytes, codec=codec)
        except IpcError as exc:
            return self._refuse_reply(conn, exc, codec)
        try:
            with _bounded(conn, self.send_timeout, "reply send"):
                conn.send_bytes(payload)
            return True
        except IpcTimeout as exc:
            # The peer stopped reading mid-reply: without this deadline the
            # handler thread sat in WriteFile until that client died, holding
            # one of the max_connections slots and blocking the transfers
            # behind it. Abandon it and let the slot go.
            self._note_timeout(exc)
            return False
        except OSError:
            return False                     # the client walked away mid-reply

    def _refuse_reply(self, conn, exc: Exception, codec: str) -> bool:
        """Answer a handler reply this server cannot frame.

        The refusal is plain strings, so either codec can carry it: the first
        attempt follows the peer's codec, the second is JSON because that is
        what every client — including one built before the binary codec — can
        read. ``False`` means even the refusal could not be delivered, and the
        connection is finished.
        """
        refusal = {"ok": False,
                   "error": f"handler reply could not be framed: {exc}"}
        for use in dict.fromkeys((codec, CODEC_JSON)):
            try:
                with _bounded(conn, self.send_timeout, "refusal send"):
                    conn.send_bytes(_encode(refusal, self.max_message_bytes,
                                            codec=use))
                return True
            except IpcTimeout as exc:
                self._note_timeout(exc)
                return False
            except (OSError, IpcError):
                continue
        return False

    def _conform(self, payload: dict) -> dict:
        """Hold one request document to the server's schema. Total by contract.

        Returns the document the handler should receive; raises
        :class:`SchemaError` (and nothing else) when the request deviates. A
        callable schema is allowed to return ``None`` to mean "unchanged", so a
        validator written for a single route can check and hand back nothing.

        The failure this closes: before the schema layer, whatever ``_decode``
        produced went to the handler, so a wrong-typed ``op`` or a renamed field
        surfaced as the handler's own ``TypeError``/``KeyError`` — reported to
        the peer as the server's internals, after partially running.
        """
        schema = self.schema
        if schema is None:
            return payload
        try:
            if isinstance(schema, RequestSchema):
                conformed = _conform_document(payload, schema)
                self.last_schema_diagnostics = conformed.diagnostics
                return conformed.document
            validated = schema(payload)
        except SchemaError:
            raise
        except Exception as exc:  # noqa: BLE001 - a validator must not kill the thread
            # A schema callable that raises its own exception is still a
            # refusal to accept this document, not a dead connection.
            raise SchemaError(
                f"schema validator failed: {type(exc).__name__}: {exc}",
                name=getattr(schema, "name", "request")) from exc
        if validated is None:
            validated = payload
        if not isinstance(validated, dict):
            raise SchemaError(
                f"schema validator returned {type(validated).__name__}, "
                "expected a mapping", name=getattr(schema, "name", "request"))
        self.last_schema_diagnostics = {}
        return validated

    def _handle(self, conn):
        # With the default auto codec, replies follow the codec the peer's frame
        # declared, so a client built before the binary codec existed keeps
        # reading JSON. A server pinned with codec=... always answers in that
        # codec. Until a frame is read there is nothing to follow, and JSON is
        # the codec every peer can parse.
        codec = CODEC_JSON
        try:
            while not self._stop.is_set():
                try:
                    ready = conn.poll(self.idle_timeout)
                except (OSError, EOFError):
                    break                    # peer vanished while we waited
                if not ready:
                    break                    # idle client, do not pin a thread
                try:
                    with _bounded(conn, self.recv_timeout, "frame read"):
                        raw = conn.recv_bytes(maxlength=self.max_message_bytes)
                except IpcTimeout as exc:
                    # The frame started but did not finish inside recv_timeout.
                    # Nothing after it can be trusted, and the rest of a torn
                    # frame may never arrive: drop the connection instead of
                    # waiting on it forever.
                    self._note_timeout(exc)
                    break
                except EOFError:
                    break                # the client left without sending anything
                except OSError as exc:
                    self._reply(conn, {"ok": False,
                                       "error": f"message rejected: {exc}"})
                    break
                if self.codec == CODEC_AUTO:
                    try:
                        codec = frame_codec(raw)
                    except WireError as exc:
                        # ``recv_bytes`` hands over bytes, so this is the parse
                        # contract regressing rather than a peer's frame: answer
                        # it the same way as any other unusable frame.
                        self._reply(conn, {"ok": False, "error": str(exc)}, codec)
                        break
                else:
                    codec = self.codec
                try:
                    msg = _decode(raw)
                except IpcError as exc:
                    # _decode normalises every parse failure (bad JSON, bad
                    # UTF-8, a nesting depth that exhausted the stack) so this
                    # one clause covers all of them and the client always gets
                    # a refusal it can read.
                    self._reply(conn, {"ok": False, "error": str(exc)}, codec)
                    break
                except MemoryError as exc:
                    # The frame was never judged: this process ran out of memory
                    # rebuilding it (abrasax_agents.bus.wire does not relabel that as a bad
                    # document). There is no honest refusal to send — framing one
                    # needs the same memory that just failed — so log it and let
                    # the peer see EOF. It cannot tell that from a dead bus,
                    # because under OOM that is what it is looking at.
                    logger.error("out of memory decoding a frame on %s: %s",
                                 self.pipe, exc)
                    break
                except Exception as exc:  # noqa: BLE001 - the parse contract broke
                    # _decode is total by contract, so this fires only if that
                    # contract regresses. Answer instead of letting the handler
                    # thread die with the refusal unsent: a client that sees a
                    # silent EOF cannot tell a bad frame from a dead bus.
                    self._reply(conn, {"ok": False,
                                       "error": "undecodable frame: "
                                                f"{type(exc).__name__}: {exc}"}, codec)
                    break
                if not isinstance(msg, dict):
                    msg = {"value": msg}
                if self.token is not None:
                    offered = msg.get("token")
                    # compare bytes: compare_digest(str, str) raises TypeError on
                    # any non-ASCII token, which killed the handler thread and
                    # left the client with a silent EOF
                    if not isinstance(offered, str) or not hmac.compare_digest(
                            offered.encode("utf-8"), self.token.encode("utf-8")):
                        self._reply(conn, {"ok": False, "error": "unauthorized"},
                                    codec)
                        break
                payload = {k: v for k, v in msg.items() if k != "token"}
                try:
                    payload = self._conform(payload)
                except SchemaError as exc:
                    # The frame was fine; the document inside it was not. Answer
                    # with the deviations and keep the connection: a peer that
                    # built the wrong request can correct it and retry on the
                    # same pipe, and no handler saw half a request.
                    self.schema_rejections += 1
                    self.last_schema_error = str(exc)
                    logger.warning("schema deviation refused on %s: %s",
                                   self.pipe, exc)
                    self._reply(conn, exc.to_dict(), codec)
                    continue
                try:
                    reply = self.handler(payload)
                except Exception as exc:  # noqa: BLE001 - reported to the client
                    reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                if not self._reply(conn, reply, codec):
                    break
                if payload.get("op") == "shutdown":
                    self._stop.set()
                    threading.Thread(target=self._wake, daemon=True,
                                     name="abrasax-ipc-wake").start()
                    break
        finally:
            self._slots.release()
            try:
                conn.close()
            except OSError:
                pass


def send(msg: Any, pipe: str = DEFAULT_PIPE, timeout: float = 5.0,
         token: str | None = None, codec: str = CODEC_AUTO, *,
         retries: int = DEFAULT_RETRIES,
         backoff: float = DEFAULT_RETRY_BACKOFF,
         send_timeout: float | None = None) -> dict:
    """Send one message and return the reply.

    Never raises for an unreachable pipe, an unencodable payload or a bad
    reply: a health check has to be able to report "down" instead of dying with
    a traceback. Failures are ``{"ok": False, "error": ...}``.

    ``codec`` defaults to auto, which frames in MessagePack. A server built
    before the binary codec existed answers such a frame with "not a JSON
    message"; that is a refusal, not a delivery (the handler never ran), so the
    call is retried once in JSON and the pipe is remembered as JSON-only for
    the life of this process. The cost is one extra round-trip per legacy pipe,
    once — and zero configuration.

    The retry is deliberately narrow: it needs a reply that *parsed* and says
    the server could not read JSON. A reply that fails to decode is a broken
    peer, and re-sending would duplicate a message the handler may have seen.

    Timeouts and retries
    --------------------
    ``send_timeout`` bounds the write itself (default: ``timeout``); the reply
    wait that follows is bounded by ``timeout``, so one attempt costs at most
    their sum. A write that raises is the case a high-throughput transfer
    actually hits when a server goes away mid-frame, so it is retried up to
    ``retries`` times (2) with ``backoff`` doubling from 50 ms and capped at
    :data:`MAX_RETRY_BACKOFF`. Only an *undelivered* frame is retried: a failed
    connect, or a write that raised — on a message-mode pipe a frame arrives
    whole or not at all, so a write that failed never reached a handler.

    A reply wait that times out is **not** retried, even with retries left: the
    handler may have run and the reply may be lost, and a second attempt would
    deliver the same request twice. That failure reports
    ``"no reply within Ns"`` with ``attempts: 1`` — the count says how many
    attempts happened, not how many were allowed. Every failure this function
    builds itself carries ``"attempts"``; a dict received from the server is
    returned untouched.
    """
    address = _normalise(pipe)
    token = _token(token)
    if token is not None and isinstance(msg, dict) and "token" not in msg:
        msg = {**msg, "token": token}
    if codec not in CODECS:
        return {"ok": False, "pipe": address,
                "error": f"codec must be one of {CODECS}, not {codec!r}"}
    try:
        retries = int(retries)
        backoff = float(backoff)
        send_timeout = float(timeout if send_timeout is None else send_timeout)
    except (TypeError, ValueError):
        return {"ok": False, "pipe": address,
                "error": "retries, backoff and send_timeout must be numbers"}
    if retries < 0:
        return {"ok": False, "pipe": address,
                "error": f"retries must be >= 0, not {retries}"}
    if backoff < 0:
        return {"ok": False, "pipe": address,
                "error": f"backoff must be >= 0, not {backoff}"}
    if send_timeout <= 0:
        return {"ok": False, "pipe": address,
                "error": f"send_timeout must be > 0, not {send_timeout}"}

    negotiated = codec
    if negotiated == CODEC_AUTO and address in _JSON_ONLY_PIPES:
        negotiated = CODEC_JSON

    def _once(use: str):
        """One attempt -> (reply, codec used, parsed?, retryable?, local?).

        ``retryable`` is true only when the frame provably never reached a
        handler. ``local`` marks a dict built here rather than received from a
        peer, so the attempt count is never added to a server's own refusal.
        """
        try:
            payload = _encode(msg, MAX_MESSAGE_BYTES, codec=use)
        except IpcError as exc:
            return ({"ok": False, "error": str(exc), "pipe": address},
                    "", False, False, True)
        used = frame_codec(payload)
        try:
            conn = _connect(address)
        except (OSError, ValueError) as exc:
            return ({"ok": False, "pipe": address,
                     "error": f"cannot connect: {type(exc).__name__}: {exc}"},
                    used, False, True, True)
        try:
            try:
                # Separate deadlines on purpose: a write that outlives
                # send_timeout is provably undelivered (a message-mode pipe
                # delivers a message whole or not at all), so it may be
                # retried. Once the write has returned, this frame is
                # *delivered* and no later timeout may be mistaken for one
                # that can be re-sent.
                with _bounded(conn, send_timeout, "send"):
                    conn.send_bytes(payload)
            except IpcTimeout:
                return ({"ok": False, "pipe": address,
                         "error": f"send exceeded {send_timeout}s"},
                        used, False, True, True)
            except (OSError, EOFError, ValueError) as exc:
                return ({"ok": False, "pipe": address,
                         "error": f"send failed: {type(exc).__name__}: {exc}"},
                        used, False, True, True)
            if not conn.poll(timeout):
                return ({"ok": False, "pipe": address,
                         "error": f"no reply within {timeout}s"},
                        used, False, False, True)
            # Bound the read itself, not the wait: poll() already owns the
            # wait and its failure has the precise "no reply" message. This
            # arm covers the case poll() reported a frame that never finishes.
            with _bounded(conn, timeout, "reply read"):
                raw = conn.recv_bytes(maxlength=MAX_MESSAGE_BYTES)
            reply = _decode(raw)
            if not isinstance(reply, dict):
                return ({"ok": False, "pipe": address,
                         "error": "reply was not a JSON object: "
                                  f"{type(reply).__name__}"}, used, True, False, True)
            return reply, used, True, False, False
        except IpcTimeout as exc:
            return ({"ok": False, "pipe": address,
                     "error": f"{exc}; the handler may have run, so the "
                              "request was not retried"},
                    used, False, False, True)
        except (OSError, EOFError, IpcError, ValueError) as exc:
            # EOFError: the server closed without a frame (e.g. a handler reply
            # that could not be encoded). IpcError: the frame arrived but is not
            # decodable, or nests too deeply to parse. Each is a failed call,
            # not an unhandled exception: this function never raises.
            return ({"ok": False, "pipe": address,
                     "error": f"bad reply: {type(exc).__name__}: {exc}"},
                    used, False, False, True)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _with_retries(use: str):
        attempts = 0
        while True:
            attempts += 1
            reply, used, parsed, retryable, local = _once(use)
            if not retryable or attempts > retries:
                break
            delay = min(backoff * (2 ** (attempts - 1)), MAX_RETRY_BACKOFF)
            logger.warning("retrying %s in %.2fs after attempt %d failed: %s",
                           address, delay, attempts, reply.get("error"))
            if delay > 0:
                time.sleep(delay)
        if local and reply.get("ok") is not True:
            reply["attempts"] = attempts
        return reply, used, parsed

    reply, used, parsed = _with_retries(negotiated)
    if (parsed and used == CODEC_BINARY and reply.get("ok") is False
            and "not a JSON message" in str(reply.get("error", ""))):
        _JSON_ONLY_PIPES.add(address)
        reply, _, _ = _with_retries(CODEC_JSON)
    return reply


def main(argv=None):
    import argparse

    ap = argparse.ArgumentParser(prog="abrasax_agents.bus.ipc")
    ap.add_argument("op", choices=["serve", "ping", "send"])
    ap.add_argument("--pipe", default=DEFAULT_PIPE)
    ap.add_argument("--message", default='{"op":"ping"}')
    ap.add_argument("--token", default=None,
                    help="shared token (default: $ABRASAX_IPC_TOKEN)")
    ap.add_argument("--max-connections", type=int, default=DEFAULT_MAX_CONNECTIONS)
    ap.add_argument("--codec", choices=list(CODECS), default=CODEC_AUTO,
                    help="wire codec: auto prefers MessagePack and falls back "
                         "to JSON per frame (default)")
    args = ap.parse_args(argv)

    if args.op == "serve":
        try:
            srv = IpcServer(args.pipe, token=args.token,
                            max_connections=args.max_connections,
                            codec=args.codec).start()
        except IpcError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
            return 2
        print(json.dumps({"serving": srv.pipe, "pid": os.getpid()}), flush=True)
        try:
            while srv.is_serving():
                time.sleep(0.2)
        except KeyboardInterrupt:
            pass
        finally:
            srv.stop()
        if srv.error:
            print(json.dumps({"ok": False, "error": srv.error}), file=sys.stderr)
            return 3
        return 0

    try:
        message = json.loads(args.message)
    except json.JSONDecodeError as exc:
        print(json.dumps({"ok": False,
                          "error": f"--message is not JSON: {exc}"}), file=sys.stderr)
        return 2
    reply = send(message, pipe=args.pipe, token=args.token, codec=args.codec)
    print(json.dumps(reply, indent=2))
    return 0 if reply.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
