"""Wire protocols for provider routes to the model gateway."""

from enum import StrEnum


class GatewayProtocol(StrEnum):
    """The wire protocol a harness uses to reach the model gateway."""

    OPENAI_COMPATIBLE = "openai_compatible"
    ANTHROPIC_COMPATIBLE = "anthropic_compatible"
    UNPROVEN = "unproven"
