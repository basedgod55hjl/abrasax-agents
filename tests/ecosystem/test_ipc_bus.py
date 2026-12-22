"""adversarial tests for abrasax.ipc — a live named pipe, not a mock.

Every case below failed against the shipped module before it was fixed:

  * a client that walked away before the reply dumped a BrokenPipeError
    traceback out of the handler thread;
  * `send()` with no server raised FileNotFoundError, so `abrasax.ipc ping`
    printed a traceback and exited 1 instead of reporting "down";
  * `--message '{not json'` died with a JSONDecodeError traceback;
  * the second `start()` on one object raised a bare PermissionError from
    CreateNamedPipe, and a second server on the same pipe raised the same
    PermissionError with no hint that the pipe was taken;
  * a bare pipe name ("my-bus") produced `Family AF_UNIX is not recognized`;
  * the wire format was pickle, so any local process able to open the pipe could
    hand the server an object graph to execute during unpickling, and a claimed
    frame length was allocated unchecked;
  * `json.loads` walks nested documents recursively, so a 4 KB frame of
    `[[[[...` raised RecursionError, which is not a ValueError, killed the
    handler thread and left the client with a silent EOF instead of a refusal;
  * connections were unbounded (40 concurrent clients -> 40 threads) and an idle
    client pinned its thread forever;
  * `stop()` set the stop flag and then closed the listener underneath a blocked
    `accept()`, which Windows does not cancel, and the shutdown op left the pipe
    claimed and the thread parked.
"""
from __future__ import annotations

import json
import pickle
import os
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

def _env():
    import os
    e = os.environ.copy()
    e["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + e.get("PYTHONPATH", "")
    return e


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from abrasax_agents.bus import ipc, wire  # noqa: E402
from multiprocessing.connection import Client  # noqa: E402

#: An unhandled exception in a handler thread must fail a test, not warn. pytest
#: raises PytestUnhandledThreadExceptionWarning for exactly that; under the old
#: code these tests "passed" while the traceback scrolled past in the report.
pytestmark = pytest.mark.filterwarnings(
    "error::pytest.PytestUnhandledThreadExceptionWarning")


@pytest.fixture
def pipe():
    return ipc.server_address(f"abrasax-test-{uuid.uuid4().hex[:10]}")


@pytest.fixture
def server(pipe):
    made = []

    def make(**kwargs):
        srv = ipc.IpcServer(pipe, **kwargs).start()
        made.append(srv)
        return srv

    yield make
    for srv in made:
        srv.stop()


@pytest.fixture
def no_thread_tracebacks():
    """Fail the test if any handler thread dies with an unhandled exception."""
    seen = []
    original = threading.excepthook

    def hook(args):
        seen.append(f"{args.thread.name}: {args.exc_type.__name__}: {args.exc_value}")

    threading.excepthook = hook
    try:
        yield seen
    finally:
        threading.excepthook = original


def raw(address, timeout=5.0):
    conn = Client(address, family="AF_PIPE")
    return conn


# ---------------------------------------------------------------- basics
def test_roundtrip(server, pipe):
    server()
    reply = ipc.send({"op": "ping", "n": 1}, pipe=pipe, timeout=3)
    assert reply == {"ok": True, "echo": {"op": "ping", "n": 1}}


def test_many_messages_on_one_connection(server, pipe):
    server()
    conn = raw(pipe)
    try:
        for i in range(5):
            conn.send_bytes(json.dumps({"op": "ping", "i": i}).encode())
            assert json.loads(conn.recv_bytes())["echo"]["i"] == i
    finally:
        conn.close()


def test_non_object_message_is_wrapped(server, pipe):
    server(handler=lambda m: {"got": m})
    assert ipc.send(["a", "b"], pipe=pipe, timeout=3) == {"got": {"value": ["a", "b"]}}


def test_handler_exception_is_reported_not_crashed(server, pipe, no_thread_tracebacks):
    def boom(_msg):
        raise RuntimeError("handler exploded")

    server(handler=boom)
    reply = ipc.send({"op": "x"}, pipe=pipe, timeout=3)
    assert reply == {"ok": False, "error": "RuntimeError: handler exploded"}
    assert no_thread_tracebacks == []
    # the server keeps serving after a handler error
    assert ipc.send({"op": "y"}, pipe=pipe, timeout=3)["ok"] is False


def test_concurrent_clients(server, pipe):
    server()
    replies, errors = [], []

    def worker(i):
        try:
            replies.append(ipc.send({"op": "ping", "i": i}, pipe=pipe, timeout=5))
        except Exception as exc:                     # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert errors == []
    assert len(replies) == 12 and all(r["ok"] for r in replies)


# ---------------------------------------------------------------- lifecycle
def test_start_is_idempotent(server, pipe):
    srv = server()
    before = threading.active_count()
    assert srv.start() is srv
    assert srv.is_serving() is True
    assert threading.active_count() <= before + 1
    assert ipc.send({"op": "ping"}, pipe=pipe, timeout=3)["ok"] is True


def test_second_server_says_the_pipe_is_taken(server, pipe):
    server()
    with pytest.raises(ipc.IpcError, match="probably owns"):
        ipc.IpcServer(pipe).start()


def test_bare_pipe_name_is_accepted(pipe):
    name = pipe.split("\\")[-1]
    srv = ipc.IpcServer(name).start()
    try:
        assert srv.pipe == ipc.server_address(name)
        assert ipc.send({"op": "ping"}, pipe=name, timeout=3)["ok"] is True
    finally:
        srv.stop()


def test_stop_terminates_the_loop(server, pipe):
    srv = server()
    assert srv.is_serving() is True
    assert srv.stop(timeout=3) is True
    assert srv.is_serving() is False
    assert srv._thread.is_alive() is False


def test_stop_is_idempotent_and_safe_before_start(pipe):
    never = ipc.IpcServer(pipe)
    assert never.stop() is True
    srv = ipc.IpcServer(pipe).start()
    assert srv.stop() is True
    assert srv.stop() is True


def test_shutdown_op_stops_the_server_and_frees_the_pipe(server, pipe):
    srv = server()
    reply = ipc.send({"op": "shutdown"}, pipe=pipe, timeout=3)
    assert reply["ok"] is True
    deadline = time.time() + 3
    while srv.is_serving() and time.time() < deadline:
        time.sleep(0.05)
    assert srv.is_serving() is False
    srv._thread.join(3)
    assert srv._thread.is_alive() is False
    # the pipe is released: a later send reports down instead of hanging
    assert ipc.send({"op": "ping"}, pipe=pipe, timeout=1)["ok"] is False


# ---------------------------------------------------------------- wire format
def test_oversized_frame_is_refused_before_it_is_read(server, pipe):
    srv = server()
    conn = raw(pipe)
    outcome = None
    try:
        try:
            conn.send_bytes(json.dumps("x" * (2 * ipc.MAX_MESSAGE_BYTES)).encode())
            outcome = json.loads(conn.recv_bytes())
        except (BrokenPipeError, EOFError, OSError) as exc:
            # the server refused at the length header and closed; a half-sent
            # frame may break the writer, which is the refusal working
            outcome = {"ok": False, "error": type(exc).__name__}
    finally:
        conn.close()
    assert outcome["ok"] is False
    assert "rejected" in outcome["error"] or "Error" in outcome["error"]
    assert srv.is_serving() is True
    assert ipc.send({"op": "ping"}, pipe=pipe, timeout=3)["ok"] is True


def test_client_refuses_to_send_an_oversized_message(server, pipe):
    server()
    reply = ipc.send({"blob": "x" * (2 * ipc.MAX_MESSAGE_BYTES)}, pipe=pipe, timeout=3)
    assert reply["ok"] is False and "limit" in reply["error"]

def test_deeply_nested_frame_is_refused_with_a_reply(server, pipe, no_thread_tracebacks):
    """json.loads recurses: 2000 levels is a 4 KB frame and exhausted the stack.

    RecursionError is not a ValueError, so the old ``except ValueError`` missed
    it: the handler thread died with a traceback and the client got EOF instead
    of the refusal the wire contract promises. The frame is legal by length, so
    only a parse-time guard can refuse it.
    """
    srv = server()
    conn = raw(pipe)
    try:
        conn.send_bytes(b"[" * 2000 + b"]" * 2000)
        assert conn.poll(5.0) is True, "server neither replied nor closed"
        try:
            reply = json.loads(conn.recv_bytes())
        except (EOFError, OSError):
            reply = None
    finally:
        conn.close()
    assert reply is not None, "server closed the connection without a refusal"
    assert reply["ok"] is False and "JSON" in reply["error"]
    assert no_thread_tracebacks == []
    assert srv.is_serving() is True
    assert ipc.send({"op": "ping"}, pipe=pipe, timeout=3)["ok"] is True


def test_client_survives_a_reply_it_cannot_decode(pipe):
    """`send()` documents that it never raises; a bad reply is a failed call."""
    from multiprocessing.connection import Listener

    listener = Listener(pipe, family="AF_PIPE", backlog=4)
    nested = b"[" * 2000 + b"]" * 2000

    def serve():
        try:
            conn = listener.accept()
            conn.recv_bytes()
            conn.send_bytes(nested)
            conn.close()
        except (OSError, EOFError):
            pass

    threading.Thread(target=serve, daemon=True, name="bad-reply-server").start()
    try:
        reply = ipc.send({"op": "ping"}, pipe=pipe, timeout=5)
    finally:
        listener.close()
    assert reply["ok"] is False and "bad reply" in reply["error"]


def test_deeply_nested_handler_reply_is_a_clean_failure(server, pipe, no_thread_tracebacks):
    """json.dumps recurses too: a handler's nested reply must not kill the thread."""
    nested: list = []
    for _ in range(2000):
        nested = [nested]

    def handler(msg):
        # only the first request is unframeable; the ping below must still work
        if msg.get("op") == "x":
            return {"ok": True, "deep": nested}
        return {"ok": True, "echo": msg}

    srv = server(handler=handler)
    reply = ipc.send({"op": "x"}, pipe=pipe, timeout=5)
    assert reply["ok"] is False
    assert no_thread_tracebacks == []
    assert srv.is_serving() is True
    assert ipc.send({"op": "ping"}, pipe=pipe, timeout=3)["ok"] is True



def test_pickle_payload_is_not_executed(server, pipe, tmp_path):
    """The pre-fix server unpickled whatever arrived: this payload would run."""
    marker = tmp_path / "pwned.txt"

    class Evil:
        def __reduce__(self):
            return (open, (str(marker), "w"))

    srv = server()
    conn = raw(pipe)
    try:
        conn.send_bytes(pickle.dumps(Evil()))
        reply = json.loads(conn.recv_bytes())
    finally:
        conn.close()
    assert reply["ok"] is False
    assert "JSON" in reply["error"]
    assert not marker.exists(), "server unpickled a client payload"
    assert srv.is_serving() is True


def test_non_json_handler_reply_is_a_clean_failure(server, pipe, no_thread_tracebacks):
    srv = server(handler=lambda _m: object())
    reply = ipc.send({"op": "x"}, pipe=pipe, timeout=3)
    assert reply["ok"] is False
    assert no_thread_tracebacks == []
    assert srv.is_serving() is True


def test_unframeable_handler_reply_is_refused_by_name(server, pipe, no_thread_tracebacks):
    """A reply the codec cannot carry must not read as a dead bus.

    Before the refusal existed the server closed the connection with nothing
    sent, so `send()` reported ``bad reply: EOFError`` — the same answer it
    gives when nothing is listening. The failure was the handler's, and it must
    say so.
    """
    srv = server(handler=lambda _m: {"ok": True, "v": object()})
    reply = ipc.send({"op": "x"}, pipe=pipe, timeout=3)
    assert reply["ok"] is False
    assert "could not be framed" in reply["error"]
    assert no_thread_tracebacks == []
    assert srv.is_serving() is True


def test_a_refused_reply_does_not_end_the_connection(server, pipe,
                                                    no_thread_tracebacks):
    """The stream is intact after a bad reply: a good request still answers."""
    def handler(msg):
        if msg.get("op") == "bad":
            return [object()]          # a list of one unframeable element
        return {"ok": True, "echo": msg}

    server(handler=handler)
    conn = raw(pipe)
    try:
        conn.send_bytes(wire.encode({"op": "bad"}))
        first = wire.decode(conn.recv_bytes())
        assert first["ok"] is False and "could not be framed" in first["error"]
        conn.send_bytes(wire.encode({"op": "ping"}))
        second = wire.decode(conn.recv_bytes())
        assert second["ok"] is True and second["echo"]["op"] == "ping"
    finally:
        conn.close()
    assert no_thread_tracebacks == []


def test_client_failure_never_raises():
    reply = ipc.send({"op": "ping"}, pipe=ipc.server_address(f"nothing-{uuid.uuid4().hex}"),
                     timeout=1)
    assert reply["ok"] is False
    assert "cannot connect" in reply["error"]
    assert ipc.send({"obj": object()}, pipe="x", timeout=1)["ok"] is False


# ---------------------------------------------------------------- limits
def test_idle_client_is_dropped_without_pinning_a_thread(server, pipe):
    srv = server(idle_timeout=0.5)
    conn = raw(pipe)
    try:
        assert conn.poll(3.0) is True          # server closed the idle connection
        with pytest.raises((EOFError, OSError)):
            conn.recv_bytes()
    finally:
        conn.close()
    assert srv.is_serving() is True
    assert ipc.send({"op": "ping"}, pipe=pipe, timeout=3)["ok"] is True


def test_connection_cap_refuses_instead_of_queueing(pipe):
    gate = threading.Event()

    def slow(msg):
        gate.wait(5)
        return {"ok": True, "echo": msg}

    srv = ipc.IpcServer(pipe, handler=slow, max_connections=2).start()
    conns = []
    try:
        for _ in range(2):
            c = raw(pipe)
            c.send_bytes(json.dumps({"op": "work"}).encode())
            conns.append(c)
        # wait until both slots are actually taken; a fixed sleep raced the
        # accept loop under load and made this test flaky in a batched run
        deadline = time.monotonic() + 5.0
        while srv._slots._value > 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert srv._slots._value == 0, "the two handlers never claimed their slots"
        reply = ipc.send({"op": "work"}, pipe=pipe, timeout=3)
        assert reply["ok"] is False and "too many connections" in reply["error"]
    finally:
        gate.set()
        for c in conns:
            try:
                c.close()
            except OSError:
                pass
        srv.stop()


def test_client_disconnect_before_reply_does_not_kill_the_server(
        server, pipe, no_thread_tracebacks):
    def slow(msg):
        time.sleep(0.3)
        return {"ok": True, "echo": msg}

    srv = server(handler=slow)
    conn = raw(pipe)
    conn.send_bytes(json.dumps({"op": "slow"}).encode())
    conn.close()                                 # walk away before the reply
    time.sleep(0.7)
    assert no_thread_tracebacks == []
    assert srv.is_serving() is True
    assert ipc.send({"op": "ping"}, pipe=pipe, timeout=3)["ok"] is True


# ---------------------------------------------------------------- auth
def test_token_is_required_when_configured(server, pipe):
    calls = []
    srv = server(token="s3cret", handler=lambda m: calls.append(m) or {"ok": True})

    assert ipc.send({"op": "ping"}, pipe=pipe, timeout=3) == {
        "ok": False, "error": "unauthorized"}
    assert ipc.send({"op": "ping", "token": "wrong"}, pipe=pipe, timeout=3)["ok"] is False
    assert calls == []

    ok = ipc.send({"op": "ping"}, pipe=pipe, timeout=3, token="s3cret")
    assert ok["ok"] is True
    assert calls == [{"op": "ping"}]             # the token never reaches the handler
    assert srv.is_serving() is True


def test_token_from_environment(server, pipe, monkeypatch):
    server(token="envtok", handler=lambda m: {"ok": True, "echo": m})
    monkeypatch.setenv("ABRASAX_IPC_TOKEN", "envtok")
    assert ipc.send({"op": "ping"}, pipe=pipe, timeout=3)["ok"] is True


def test_non_ascii_token_is_compared_safely(server, pipe):
    """compare_digest(str, str) raises TypeError on non-ASCII: the thread died.

    The module-level filter turns that TypeError into a test failure, so simply
    reaching the assertions below with a non-ASCII token proves it is gone.
    """
    server(token="tökén-ü", handler=lambda m: {"ok": True, "echo": m})
    assert ipc.send({"op": "ping"}, pipe=pipe, timeout=3, token="tökén-ü")["ok"] is True
    assert ipc.send({"op": "ping"}, pipe=pipe, timeout=3, token="wrong")["ok"] is False
    assert ipc.send({"op": "ping"}, pipe=pipe, timeout=3)["ok"] is False


def test_unicode_payload_round_trips(server, pipe):
    server()
    text = "héllo — 世界 🜏"
    reply = ipc.send({"op": "ping", "s": text}, pipe=pipe, timeout=3)
    assert reply["ok"] is True and reply["echo"]["s"] == text


def test_large_but_legal_frame_round_trips(server, pipe):
    server()
    blob = "x" * (900 * 1024)
    reply = ipc.send({"op": "ping", "blob": blob}, pipe=pipe, timeout=10)
    assert reply["ok"] is True and len(reply["echo"]["blob"]) == len(blob)


def test_invalid_limits_are_refused(pipe):
    with pytest.raises(ipc.IpcError, match="idle_timeout"):
        ipc.IpcServer(pipe, idle_timeout=0)
    with pytest.raises(ipc.IpcError, match="max_message_bytes"):
        ipc.IpcServer(pipe, max_message_bytes=0)
    with pytest.raises(ipc.IpcError, match="send_timeout"):
        ipc.IpcServer(pipe, send_timeout=0)
    with pytest.raises(ipc.IpcError, match="recv_timeout"):
        ipc.IpcServer(pipe, recv_timeout=0)
    with pytest.raises(ipc.IpcError, match="pipe address"):
        ipc.IpcServer(None)


def test_client_refuses_nonsense_retry_settings(pipe):
    """send() never raises, so a bad knob is a reported failure like any other."""
    assert ipc.send({"op": "x"}, pipe=pipe, retries=-1)["error"].startswith("retries")
    assert ipc.send({"op": "x"}, pipe=pipe, backoff=-1)["error"].startswith("backoff")
    assert ipc.send({"op": "x"}, pipe=pipe, send_timeout=0)["error"].startswith(
        "send_timeout")


def test_handler_must_return_a_json_object(server, pipe):
    server(handler=lambda m: [1, 2, 3])
    reply = ipc.send({"op": "x"}, pipe=pipe, timeout=3)
    assert reply["ok"] is False and "not a JSON object" in reply["error"]


# ---------------------------------------------------------------- CLI
def cli(*args):
    import subprocess
    return subprocess.run([sys.executable, "-m", "abrasax_agents.bus.ipc", *args],
                          cwd=str(ROOT), capture_output=True, text=True, timeout=60, env=_env())


def test_cli_ping_without_a_server_reports_down():
    p = cli("ping", "--pipe", ipc.server_address(f"none-{uuid.uuid4().hex}"))
    assert p.returncode == 1
    doc = json.loads(p.stdout)
    assert doc["ok"] is False and "cannot connect" in doc["error"]
    assert "Traceback" not in p.stderr


def test_cli_rejects_bad_json_cleanly():
    p = cli("send", "--message", "{not json")
    assert p.returncode == 2
    assert "not JSON" in json.loads(p.stderr)["error"]
    assert "Traceback" not in p.stderr


def test_cli_ping_against_a_live_server(pipe):
    srv = ipc.IpcServer(pipe).start()
    try:
        p = cli("ping", "--pipe", pipe)
        assert p.returncode == 0, p.stderr[-300:]
        assert json.loads(p.stdout)["ok"] is True
    finally:
        srv.stop()


def test_main_cli_ipc_ping_and_serve(pipe):
    """`abrasax ipc` (the real CLI) must behave like `python -m abrasax.ipc`."""
    import subprocess

    def cli(*args):
        return subprocess.run([sys.executable, "-m", "abrasax_agents", "ipc", *args],
                              cwd=str(ROOT), capture_output=True, text=True, timeout=60, env=_env())

    srv = ipc.IpcServer(pipe).start()
    try:
        up = cli("ping", "--pipe", pipe)
        assert up.returncode == 0, up.stderr[-300:]
        assert json.loads(up.stdout)["ok"] is True

        taken = cli("serve", "--pipe", pipe)
        assert taken.returncode == 2
        assert "probably owns" in json.loads(taken.stderr)["error"]
    finally:
        srv.stop()

    down = cli("ping", "--pipe", pipe)
    assert down.returncode == 1
    assert "cannot connect" in json.loads(down.stdout)["error"]

    bad = cli("send", "--message", "{bad")
    assert bad.returncode == 2
    assert "not JSON" in bad.stderr
    assert "Traceback" not in bad.stderr


def test_cli_serve_refuses_a_taken_pipe(pipe):
    srv = ipc.IpcServer(pipe).start()
    try:
        p = cli("serve", "--pipe", pipe)
        assert p.returncode == 2
        assert "probably owns" in json.loads(p.stderr)["error"]
    finally:
        srv.stop()


# ------------------------------------------------- transport deadlines, retries
def test_client_retries_a_transport_failure_that_never_delivered(server, pipe, monkeypatch):
    """A refused connect is retried: the frame provably never reached a handler.

    The injected fault is a transport one on purpose. A dump of a live server is
    not reproducible, but "connect failed twice, then succeeded" is exactly what
    a server that is still starting looks like, and it must cost the caller
    three attempts and one reply — not a failure.
    """
    server()
    real = ipc._connect
    calls = {"n": 0}

    def flaky(address):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise ConnectionRefusedError(10061, "pipe is busy")
        return real(address)

    monkeypatch.setattr(ipc, "_connect", flaky)
    reply = ipc.send({"op": "ping"}, pipe=pipe, timeout=3, retries=2, backoff=0)
    assert reply == {"ok": True, "echo": {"op": "ping"}}
    assert calls["n"] == 3


def test_client_retries_a_write_that_failed_mid_frame(server, pipe, monkeypatch):
    """The headline case: a write dies because the peer dropped the connection.

    A failed write is provably undelivered, so it is retried — and the handler
    still runs exactly once, which is what makes the retry safe.
    """
    seen = []
    server(handler=lambda m: seen.append(m) or {"ok": True, "echo": m})
    real = ipc._connect
    state = {"failed": False}

    class DropFirstWrite:
        def __init__(self, inner):
            self._inner = inner

        def send_bytes(self, payload):
            if not state["failed"]:
                state["failed"] = True
                raise BrokenPipeError(109, "the pipe has been ended")
            return self._inner.send_bytes(payload)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(ipc, "_connect",
                        lambda address: DropFirstWrite(real(address)))
    reply = ipc.send({"op": "ping", "n": 7}, pipe=pipe, timeout=3,
                     retries=1, backoff=0)
    assert reply == {"ok": True, "echo": {"op": "ping", "n": 7}}
    assert seen == [{"op": "ping", "n": 7}], "the frame reached the handler twice"


def test_client_reports_attempts_when_retries_are_exhausted(pipe, monkeypatch):
    def refuse(_address):
        raise FileNotFoundError(2, "no such pipe")

    monkeypatch.setattr(ipc, "_connect", refuse)
    reply = ipc.send({"op": "ping"},
                     pipe=ipc.server_address(f"nothing-{uuid.uuid4().hex}"),
                     timeout=1, retries=2, backoff=0)
    assert reply["ok"] is False
    assert "cannot connect" in reply["error"]
    assert reply["attempts"] == 3


def test_client_does_not_retry_a_timed_out_reply(server, pipe):
    """The one retry that would be a bug: the handler may already have run."""
    ran = []

    def slow(msg):
        ran.append(msg["op"])
        time.sleep(0.6)
        return {"ok": True}

    server(handler=slow)
    reply = ipc.send({"op": "once"}, pipe=pipe, timeout=0.2, retries=3, backoff=0)
    assert reply["ok"] is False
    assert "no reply within" in reply["error"]
    assert reply["attempts"] == 1
    time.sleep(0.8)                    # let the single handler finish
    assert ran == ["once"], f"the request was delivered {len(ran)} times"


def test_client_write_deadline_abandons_a_server_that_stopped_reading(pipe):
    """A server that accepts and then never reads must not hang the caller.

    The payload is larger than the named pipe's 64 KiB outbound buffer, so the
    write can only finish if the peer reads. Before send_timeout existed, this
    call blocked until the stalled server died.
    """
    from multiprocessing.connection import Listener

    listener = Listener(pipe, family="AF_PIPE", backlog=4)
    held = []

    def accept_and_stall():
        try:
            held.append(listener.accept())      # accept, then never read
        except OSError:
            pass

    threading.Thread(target=accept_and_stall, daemon=True,
                     name="stalled-server").start()
    try:
        t0 = time.monotonic()
        reply = ipc.send({"op": "blob", "blob": "x" * (900 << 10)},
                         pipe=pipe, timeout=1.0, send_timeout=0.3, retries=0)
        elapsed = time.monotonic() - t0
    finally:
        for c in held:
            try:
                c.close()
            except OSError:
                pass
        listener.close()
    assert reply["ok"] is False
    assert "send exceeded 0.3s" in reply["error"]
    assert reply["attempts"] == 1
    assert elapsed < 5.0, f"the write was not bounded ({elapsed:.1f}s)"


def test_server_abandons_a_client_that_stops_reading(pipe):
    """A dropped reader must cost a worker slot for seconds, not forever.

    The handler's reply is far bigger than the pipe buffer and the client never
    reads it, so the server is stuck mid-write. send_timeout must abandon that
    connection and release its slot, or one stalled transfer would block the
    whole bus at max_connections.
    """
    srv = ipc.IpcServer(
        pipe, max_message_bytes=2 << 20, send_timeout=0.4,
        handler=lambda m: {"ok": True, "blob": "x" * (512 << 10)}).start()
    conn = raw(pipe)
    try:
        conn.send_bytes(json.dumps({"op": "big"}).encode())
        deadline = time.monotonic() + 8.0
        while srv.transport_timeouts == 0 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert srv.transport_timeouts == 1, "the stalled reply was never abandoned"
        assert "reply send" in (srv.last_transport_error or "")
        # the slot is free: the next caller is served, and reading an
        # unread reply is what makes that possible
        assert ipc.send({"op": "ping"}, pipe=pipe, timeout=10)["ok"] is True
        assert srv.transport_timeouts == 1
    finally:
        conn.close()
        srv.stop()


def test_server_read_deadline_drops_a_frame_that_never_finishes(pipe):
    """A torn frame is a finished connection, and must not outlive recv_timeout.

    Windows pipes deliver a message whole or not at all, so this is exercised
    with a connection whose read blocks — the shape a stream transport
    (AF_UNIX) can produce in the wild.
    """
    srv = ipc.IpcServer(pipe, recv_timeout=0.2, max_connections=1)

    class Torn:
        def __init__(self):
            self.closed = threading.Event()

        def poll(self, timeout=None):
            return True                    # a frame has "started"

        def recv_bytes(self, maxlength=None):
            if self.closed.wait(10.0):     # the rest never arrives
                raise OSError(109, "the pipe has been ended")
            return b"{}"

        def send_bytes(self, payload):
            raise AssertionError("nothing may be written to a torn frame")

        def close(self):
            self.closed.set()

    torn = Torn()
    srv._slots.acquire()                   # _handle releases the slot it was given
    t0 = time.monotonic()
    srv._handle(torn)
    elapsed = time.monotonic() - t0

    assert elapsed < 2.0, f"the read was not bounded ({elapsed:.1f}s)"
    assert torn.closed.is_set()
    assert srv.transport_timeouts == 1
    assert "frame read" in (srv.last_transport_error or "")
    assert srv._slots._value == 1, "the worker slot was not released"

