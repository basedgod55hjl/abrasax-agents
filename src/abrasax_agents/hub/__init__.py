"""Agent hub: message buses, local LM Studio client, provider routing, model policy."""
from .agent_bus import AgentBus, BusMessage, get_bus, publish, subscribe
from .lmstudio import chat_completion

__all__ = ["AgentBus", "BusMessage", "get_bus", "publish", "subscribe", "chat_completion"]
