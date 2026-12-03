"""DeskPilot v2.0 General Computer-Use Harness (`deskpilot.harness`)."""

from deskpilot.harness.agent_loop import AgentRunResult, ComputerUseAgent
from deskpilot.harness.guardrail_middleware import GuardrailMiddleware, MiddlewareVerdict
from deskpilot.harness.llm_client import HarnessLLMClient, LLMToolCall, LLMTurnResponse
from deskpilot.harness.memory import ConversationMemory, ConversationTurn
from deskpilot.harness.seat_lock import DesktopSeatScheduler, SeatLease

__all__ = [
    "AgentRunResult",
    "ComputerUseAgent",
    "ConversationMemory",
    "ConversationTurn",
    "DesktopSeatScheduler",
    "GuardrailMiddleware",
    "HarnessLLMClient",
    "LLMToolCall",
    "LLMTurnResponse",
    "MiddlewareVerdict",
    "SeatLease",
]
