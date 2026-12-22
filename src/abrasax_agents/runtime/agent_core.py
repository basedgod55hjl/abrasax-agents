from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Tuple
try:  # ABRASAX_JEV
    from abrasax_jev import decide as jev_decide, yesno as jev_yesno  # noqa: F401
except Exception:
    jev_decide = jev_yesno = None


# ---- Existing core helper (kept intact) ------------------------------------

class AgentCore:
    def __init__(self):
        """Initializes the logger here if not already done."""
        # Placeholder for initialization of logger
        pass

    def check_dep(self, cmd: str) -> Tuple[bool, str]:
        """
        Checks dependency by running the provided command and returns a boolean indicating success or failure,
        along with the stripped output.

        Args:
            cmd (str): The system command to run for checking dependencies.

        Returns:
            tuple: A 2-element tuple containing a boolean flag for success/failure and the stripped output.

        Raises:
            Exception: Any unhandled exceptions are caught and their message is logged.
        """
        try:
            r = subprocess.run(cmd.split(), capture_output=True, text=True, timeout=10)
            return r.returncode == 0, r.stdout.strip()
        except subprocess.TimeoutExpired:
            self.log.warning(f"DEP_TIMEOUT: {cmd}")
            return False, "Command timed out"
        except Exception as e:
            self.log.error(f"DEP_FAIL: {cmd} - {e}")
            return False, str(e)


# ---- Abrax agent core: task/result records + in-process agent ---------------

@dataclass
class AgentTask:
    """A single unit of work handed to an agent."""

    description: str
    context: dict[str, Any] = field(default_factory=dict)
    capabilities: list[str] = field(default_factory=list)


@dataclass
class AgentResult:
    """Outcome produced by an agent for a single AgentTask."""

    agent_id: str
    success: bool
    output: str
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    duration_ms: int = 0


class AbraxAgent:
    """Lightweight, fully in-process ABRASAX agent.

    A concrete, honest registry entry: it carries identity/description/
    capabilities metadata and can execute a task. Execution is a deterministic
    rule-based pass over the task text. It does NOT call an external model or
    touch credentials. For generative inference, start the local LM Studio
    instance and connect its named pipe; that is outside this offline build.
    """

    def __init__(
        self,
        agent_id: str = "synthesizer",
        description: str = "ABRASAX swarm agent",
        capabilities: list[str] | None = None,
        color: str = "blue",
        focus: str = "",
        provider: str | None = None,
    ) -> None:
        self.agent_id = agent_id
        self.description = description
        self.capabilities = list(capabilities or [])
        self.color = color
        self.focus = focus or description
        self.provider = provider

    # -- execution ----------------------------------------------------------

    def run(self, task: AgentTask) -> AgentResult:
        """Execute the task in-process and return an AgentResult.

        Deterministic and offline: the output summarises what this agent would
        do for the task based on its capabilities. No network, no credentials.
        """
        t0 = time.monotonic()
        try:
            desc = task.description or ""
            context = task.context or {}
            caps = list(task.capabilities) or list(self.capabilities)

            lines: list[str] = []
            lines.append(f"[{self.agent_id}] {self.description}")
            lines.append("")
            lines.append(f"TASK: {desc}")
            if caps:
                lines.append(f"APPLIED-CAPABILITIES: {', '.join(caps)}")
            if context:
                lines.append(f"CONTEXT-KEYS: {', '.join(sorted(context.keys()))}")
            lines.append("")
            lines.append(f"FOCUS: {self.focus}")
            lines.append(f"OBSERVATIONS: {self._observe(desc)}")
            lines.append("")
            lines.append(
                "NOTE: in-process offline analysis (no live LLM pipe in this build); "
                "start LM Studio and connect the pipe for generative inference."
            )

            data: dict[str, Any] = {
                "agent_id": self.agent_id,
                "capabilities": list(self.capabilities),
                "focus": self.focus,
                "offline": True,
            }
            return AgentResult(
                agent_id=self.agent_id,
                success=True,
                output="\n".join(lines),
                data=data,
                error=None,
                duration_ms=int((time.monotonic() - t0) * 1000),
            )
        except Exception as exc:  # pragma: no cover - defensive
            return AgentResult(
                agent_id=self.agent_id,
                success=False,
                output="",
                data={},
                error=f"{type(exc).__name__}: {exc}",
                duration_ms=int((time.monotonic() - t0) * 1000),
            )

    async def execute(self, task: AgentTask) -> AgentResult:
        """Async alias for run; the orchestrator awaits execute."""
        return self.run(task)

    def pipe_llm_call(
        self,
        prompt: str,
        max_tokens: int = 2048,
        temperature: float = 0.3,
    ) -> dict[str, Any]:
        """Offline, deterministic digest of prompt (no network call).

        Honest fallback: this build has no live LLM pipe, so rather than
        pretending to be a generative model it returns a shaped digest that the
        orchestrator can use as a synthesis. The 'engine' data field flags the
        mechanism as 'offline-digest'.
        """
        return {
            "ok": True,
            "text": self._digest(prompt),
            "data": {
                "engine": "offline-digest",
                "agent_id": self.agent_id,
                "max_tokens": max_tokens,
                "temperature": temperature,
            },
            "error": None,
        }

    # -- internals ----------------------------------------------------------

    def _observe(self, text: str) -> str:
        lowered = text.lower()
        hits = [c for c in self.capabilities if c.replace("-", " ") in lowered]
        if hits:
            return "; ".join(hits) + " (keyword matches task description)"
        return f"no explicit keyword match; applying general {self.focus!r} lens"

    def _digest(self, prompt: str) -> str:
        stripped = prompt.strip()
        if not stripped:
            return "[offline-digest] empty prompt"
        lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
        head = lines[:8]
        joined = " | ".join(head)
        if len(head) < len(lines):
            joined += f" ... (+{len(lines) - len(head)} more lines)"
        return (
            "[offline-digest] deterministic, no LLM pipe.\n"
            f"prompt-head: {joined}\n"
            f"engine: offline-digest | agent: {self.agent_id}"
        )
