"""国内合规可切换模型网关 + 裸数字校验器。"""

from shangmao.llm.gateway import GatewayError, LLMGateway
from shangmao.llm.verifier import (
    EVENT_DOMAINS,
    SIMULATION_MARKERS,
    VerificationResult,
    verify_text,
)

__all__ = [
    "EVENT_DOMAINS",
    "SIMULATION_MARKERS",
    "GatewayError",
    "LLMGateway",
    "VerificationResult",
    "verify_text",
]
