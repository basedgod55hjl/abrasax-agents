"""agent_bus — in-process pub/sub bus for the ABRASAX agent swarm.

Rebuilt 2026-10-17 (was referenced by agents_hub/__init__.py but missing).

Design:
  - topic strings, dot-separated; wildcard subscriptions via trailing ".*"
  - thread-safe; async dispatch on a worker thread, or sync via dispatch=True
  - ring-buffer history for debugging
  - optional JEV gate: if `abrasax_jev` is importable and enabled, publish()
    consults it before delivery (noul blocks the message)

Failure containment
-------------------
One message must never end the queue. Measured 2026-11-16: a payload whose
topic was not a string made ``_matches`` raise AttributeError inside the pump
thread, the thread died, and every later message queued forever while
``get_status()`` reported ``running: False`` with no subscriber told. So:

  * ``publish()`` rejects a topic it cannot match, at the caller, before the
    message is enqueued (``TypeError``);
  * the pump guards its own dispatch, so any failure that still reaches it —
    from a message built elsewhere or a subscriber raising BaseException,
    which ``except Exception`` did not cover — is recorded and the pump
    continues;
  * ``errors`` / ``last_error`` / ``delivered`` are on ``get_status()``, so a
    queue that swallowed a failure can never look healthy.

PRIMAL_HEX: 4f5349524953424c58434b
"""
from __future__ import annotations

import json
import queue
import threading
import time
import uuid
from collections import deque
from datetime import datetime
from typing import Any, Callable

try:  # optional JEV decision gate (System One)
    import abrasax_jev as _jev  # type: ignore
except Exception:  # noqa: BLE001 - JEV is optional by design
    _jev = None

HISTORY_MAX = 256


class BusMessage:
    __slots__ = ("id", "topic", "payload", "sender", "ts")

    def __init__(self, topic: str, payload: Any, sender: str = ""):
        self.id = uuid.uuid4().hex[:12]
        self.topic = topic
        self.payload = payload
        self.sender = sender
        self.ts = datetime.now().isoformat(timespec="seconds")

    def to_dict(self) -> dict:
        return {"id": self.id, "topic": self.topic, "sender": self.sender,
                "ts": self.ts, "payload": self.payload}


class AgentBus:
    def __init__(self, jev_gate: bool = False, start_worker: bool = True):
        self._subs: dict[str, list[tuple[str, Callable]]] = {}
        self._lock = threading.RLock()
        self._q: "queue.Queue[BusMessage]" = queue.Queue()
        self.history: deque[dict] = deque(maxlen=HISTORY_MAX)
        self.jev_gate = bool(jev_gate and _jev is not None)
        self._worker = None
        self._stop = threading.Event()
        #: Deliveries that reached a subscriber, and dispatches that failed.
        #: Both are on get_status(): a queue that dropped work must not look
        #: healthy just because its thread is still alive.
        self.delivered = 0
        self.errors = 0
        self.last_error: str | None = None
        if start_worker:
            self._start_worker()

    # -- subscription ------------------------------------------------
    def subscribe(self, topic: str, callback: Callable, subscriber: str = "") -> str:
        key = topic.rstrip("*").rstrip(".") if topic.endswith("*") else topic
        wild = topic.endswith("*")
        with self._lock:
            self._subs.setdefault(key, []).append(
                (subscriber or getattr(callback, "__name__", "sub"), callback))
            if wild:
                self._subs[key].append(("__wild__", "__wild__"))  # marker
        return key

    def unsubscribe(self, topic: str, callback: Callable) -> None:
        with self._lock:
            lst = self._subs.get(topic, [])
            self._subs[topic] = [s for s in lst if s[1] is not callback]

    # -- publish -----------------------------------------------------
    def publish(self, topic: str, payload: Any = None, sender: str = "",
                dispatch: bool = False) -> BusMessage | None:
        # Refuse an unmatchable topic HERE, at the caller, while the failure is
        # still attributable to the producer. Enqueued, it would fail inside
        # _deliver and take the pump thread with it (see module docstring).
        if not isinstance(topic, str):
            raise TypeError(
                f"topic must be a string, not {type(topic).__name__}: {topic!r}")
        if not topic:
            raise TypeError("topic must be a non-empty string")
        msg = BusMessage(topic, payload, sender)
        if self.jev_gate and not self._jev_allow(msg):
            self.history.append({**msg.to_dict(), "blocked": "jev_noul"})
            return None
        self.history.append(msg.to_dict())
        if dispatch:
            self._deliver(msg)
        else:
            self._q.put(msg)
        return msg

    def _jev_allow(self, msg: BusMessage) -> bool:
        try:
            ctx = json.dumps({"topic": msg.topic, "sender": msg.sender,
                              "payload": msg.payload}, default=str)
            verdict = _jev.decide(f"bus publish {msg.topic}", context=ctx)
            return str(verdict).lower() != "noul"
        except Exception:  # noqa: BLE001 - gate failure must not stall the bus
            return True

    # -- delivery ----------------------------------------------------
    def _matches(self, sub_key: str, topic: str) -> bool:
        return topic == sub_key or topic.startswith(sub_key + ".")

    def _record_error(self, where: str, exc: BaseException,
                      msg: BusMessage | None = None) -> None:
        """Count and journal a failed dispatch. Never raises."""
        self.errors += 1
        self.last_error = f"{where}: {type(exc).__name__}: {exc}"
        entry = {"error": self.last_error, "ts": getattr(msg, "ts", None)}
        if msg is not None:
            entry["topic"] = msg.topic
        try:
            self.history.append(entry)
        except Exception:  # noqa: BLE001 - recording must not fail the caller
            pass

    def _deliver(self, msg: BusMessage) -> None:
        with self._lock:
            targets = [(name, cb) for key, subs in self._subs.items()
                       if self._matches(key, msg.topic)
                       for name, cb in subs if cb != "__wild__"]
        for name, cb in targets:
            try:
                cb(msg)
                self.delivered += 1
            except BaseException as exc:  # noqa: BLE001 - one bad agent can't kill the bus
                # BaseException, not Exception: a subscriber calling sys.exit()
                # ran on the pump thread and `except Exception` let it through,
                # which ended the queue for every later message.
                self._record_error(name, exc, msg)

    def _start_worker(self) -> None:
        def _run():
            while not self._stop.is_set():
                try:
                    msg = self._q.get(timeout=0.5)
                except queue.Empty:
                    continue
                try:
                    self._deliver(msg)
                except BaseException as exc:  # noqa: BLE001 - the pump must survive
                    # Second belt. _deliver already guards each callback, so
                    # reaching here means the dispatch itself failed (a message
                    # whose topic cannot be matched, a broken subscriber list).
                    # Dropping that one message and continuing is the whole
                    # point of a queue; dying silently was the bug.
                    self._record_error("dispatch", exc, msg)
        self._worker = threading.Thread(target=_run, daemon=True,
                                        name="abrasax-agent-bus")
        self._worker.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._worker:
            self._worker.join(timeout=timeout)

    # -- introspection -----------------------------------------------
    def topics(self) -> list[str]:
        with self._lock:
            return sorted(self._subs.keys())

    def get_status(self) -> dict:
        with self._lock:
            return {"subscribers": {k: len(v) for k, v in self._subs.items()},
                    "queued": self._q.qsize(),
                    "history_len": len(self.history),
                    "jev_gate": self.jev_gate,
                    "delivered": self.delivered,
                    "errors": self.errors,
                    "last_error": self.last_error,
                    "running": bool(self._worker and self._worker.is_alive())}


_default_bus: AgentBus | None = None
_bus_lock = threading.Lock()


def get_bus(jev_gate: bool = False) -> AgentBus:
    global _default_bus
    with _bus_lock:
        if _default_bus is None:
            _default_bus = AgentBus(jev_gate=jev_gate)
        return _default_bus


def publish(topic: str, payload: Any = None, sender: str = "",
            dispatch: bool = False) -> BusMessage | None:
    return get_bus().publish(topic, payload, sender, dispatch=dispatch)


def subscribe(topic: str, callback: Callable, subscriber: str = "") -> str:
    return get_bus().subscribe(topic, callback, subscriber)


if __name__ == "__main__":
    bus = get_bus()
    seen: list[str] = []
    subscribe("swarm", lambda m: seen.append(m.topic), "demo")
    publish("swarm.task", {"task": "smoke"}, "selftest", dispatch=True)
    print(json.dumps(get_bus().get_status()))
    print("delivered:", seen)
