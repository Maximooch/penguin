"""Runtime interfaces shared by Penguin's local gateway transports."""

from penguin.gateway.channels import (
    ChannelAdapter,
    InboundContext,
    OutboundMessage,
    SendResult,
)

__all__ = ["ChannelAdapter", "InboundContext", "OutboundMessage", "SendResult"]
