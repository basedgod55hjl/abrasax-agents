"""adversarial tests for agents.agents_hub.agent_bus — the primary message queue.

`abrasax.bus` is a facade over this module and `swarm_orchestrator` publishes
every task transition through it, so its pump is on the hot path for the whole
swarm. The failure these tests pin down was measured, not imagined: one publish
with a non-string topic raised `AttributeError` inside `_deliver`, and because
the consumer thread called `_deliver` outside any try block, the pump thread
died. `get_status()` then said ``running: False`` while every later message sat
in the queue forever and no subscriber ever heard it again.

The queue must treat one malformed message as a bad message, not as the end of
the queue:

  * `publish()` refuses a topic that cannot be matched, at the producer, so a
    poisoned message is never enqueued in the first place;
  * the pump catches *any* failure from a dispatch and keeps pumping, because
    ``except Exception`` alone let a subscriber's ``SystemExit`` kill it;
  * the failure is recorded (history + counters), so a queue that dropped work
    can never look healthy.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from abrasax_agents.hub.agent_bus import AgentBus  # noqa: E402

#: An unhandled exception on the pump thread must fail a test, not warn.
pytestmark = pytest.mark.filterwarnings(
    "error::pytest.PytestUnhandledThreadExceptionWarning")


def _wait(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.fixture
def bus():
    made = AgentBus()
    yield made
    made.stop(1.0)


# ---------------------------------------------------------------- the pump
def test_pump_survives_a_poisoned_message(bus):
    """A message that cannot be matched must not end the queue.

    Injected straight into the queue because `publish()` now rejects this at
    the producer: the pump still has to survive a bad message that reached it
    by another path (an older producer, a mutated message, a restored queue).
    """
    seen = []
    bus.subscribe("swarm", lambda m: seen.append(m.topic), "watcher")

    from abrasax_agents.hub.agent_bus import BusMessage
    bus._q.put(BusMessage(123, {"task": "poison"}, "test"))   # non-str topic

    bus.publish("swarm.after", {"task": "ok"}, "test")
    assert _wait(lambda: seen == ["swarm.after"]), seen
    assert bus.get_status()["running"] is True
    assert bus.errors >= 1
    assert "startswith" in (bus.last_error or "") or "int" in (bus.last_error or "")


def test_subscriber_raising_systemexit_does_not_kill_the_pump(bus):
    """`except Exception` did not cover SystemExit/KeyboardInterrupt."""
    seen = []

    def die(_msg):
        raise SystemExit("subscriber asked the process to stop")

    bus.subscribe("swarm", die, "quitter")
    bus.subscribe("swarm", lambda m: seen.append(m.topic), "watcher")

    bus.publish("swarm.first", {"n": 1}, "test")
    bus.publish("swarm.second", {"n": 2}, "test")

    assert _wait(lambda: len(seen) >= 2), seen
    assert bus.get_status()["running"] is True
    assert bus.errors >= 2


def test_a_dead_pump_is_visible_in_the_status(bus):
    """The counters exist so a silent queue cannot look healthy."""
    status = bus.get_status()
    assert status["delivered"] == 0
    assert status["errors"] == 0
    assert status["last_error"] is None


# ---------------------------------------------------------------- producer
def test_publish_refuses_a_topic_it_cannot_match(bus):
    """Fail at the caller, with a reason, instead of quietly killing the pump."""
    for bad in (123, None, b"swarm", ["swarm"]):
        with pytest.raises(TypeError, match="topic"):
            bus.publish(bad, {"x": 1}, "test")
    assert bus.get_status()["queued"] == 0
    assert bus.get_status()["running"] is True


def test_publish_refuses_an_empty_topic(bus):
    with pytest.raises(TypeError, match="topic"):
        bus.publish("", {"x": 1}, "test")


def test_the_queue_still_works_after_a_refused_publish(bus):
    seen = []
    bus.subscribe("swarm", lambda m: seen.append(m.topic), "watcher")
    with pytest.raises(TypeError):
        bus.publish(7, None, "test")
    bus.publish("swarm.fine", None, "test")
    assert _wait(lambda: seen == ["swarm.fine"]), seen
    assert bus.get_status()["delivered"] == 1


# ---------------------------------------------------------------- contract
def test_dispatch_true_still_raises_to_the_caller(bus):
    """The synchronous path reports the same refusal in the same way."""
    with pytest.raises(TypeError, match="topic"):
        bus.publish(None, {"x": 1}, "test", dispatch=True)
    assert bus.get_status()["running"] is True


def test_valid_topics_are_untouched(bus):
    """The guard must not narrow what a topic may be."""
    seen = []
    bus.subscribe("a.b", lambda m: seen.append(m.topic), "s")
    for topic in ("a.b", "a.b.c", "a", "a b", "swarm.task:1"):
        bus.publish(topic, None, "test")
    assert _wait(lambda: len(seen) == 2), seen   # a.b and a.b.c
