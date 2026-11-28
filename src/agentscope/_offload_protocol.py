# -*- coding: utf-8 -*-
"""Protocol for context and tool-result offload backends."""

from typing import Protocol

from .message import Msg, ToolResultBlock


class Offloader(Protocol):
    """Persist compressed context and large tool results externally."""

    async def offload_context(
        self,
        session_id: str,
        msgs: list[Msg],
    ) -> str:
        """Offload compressed context and return a reference string."""

    async def offload_tool_result(
        self,
        session_id: str,
        tool_result: ToolResultBlock,
    ) -> str:
        """Offload one tool result and return a reference string."""
