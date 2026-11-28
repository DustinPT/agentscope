# -*- coding: utf-8 -*-
"""Agent-scoped context over a shared workspace runtime."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ._base import WorkspaceBase
if TYPE_CHECKING:
    from ..app.workspace_manager._base import WorkspaceManagerBase
    from ..app.workspace_manager._runtime_state import WorkspaceRuntimeState


class AgentWorkspaceContext:
    """Bind one shared workspace runtime to a concrete agent namespace."""

    def __init__(
        self,
        runtime: WorkspaceBase,
        agent_id: str,
        manager: "WorkspaceManagerBase | None" = None,
    ) -> None:
        self.runtime = runtime
        self.agent_id = agent_id
        self._manager = manager

    @property
    def workspace_id(self) -> str:
        """Return the shared workspace identifier."""
        return self.runtime.workspace_id

    @property
    def workdir(self) -> str:
        """Return the shared builtin-tool working directory."""
        return self.runtime.workdir

    async def get_instructions(self) -> str:
        """Delegate instructions to the shared runtime."""
        return await self.runtime.get_instructions()

    async def list_tools(self):
        """Return builtin tools rooted at the shared runtime."""
        return await self.runtime.list_tools()

    def get_backend(self):
        """Return the shared builtin-tool backend."""
        return self.runtime.get_backend()

    async def get_runtime_state(self) -> "WorkspaceRuntimeState":
        """Return availability state for this workspace context."""
        if self._manager is None:
            from ..app.workspace_manager._runtime_state import WorkspaceRuntimeState

            state = WorkspaceRuntimeState()
            state.mark_ready()
            return state
        return await self._manager.get_runtime_state(self.workspace_id)

    async def wait_until_ready(
        self,
        *,
        timeout: float | None = None,
        require_workspace: bool = False,
    ) -> "WorkspaceRuntimeState":
        """Wait for the shared runtime to reach a usable state."""
        if self._manager is None:
            from ..app.workspace_manager._runtime_state import WorkspaceRuntimeState

            state = WorkspaceRuntimeState()
            state.mark_ready()
            return state
        return await self._manager.wait_until_ready(
            self.workspace_id,
            timeout=timeout,
            require_workspace=require_workspace,
        )

    def consume_tool_call_violations(
        self,
        tool_call_id: str,
    ) -> list[dict[str, Any]]:
        """Return sandbox violations when the runtime exposes them."""
        consumer = getattr(self.runtime, "consume_tool_call_violations", None)
        if consumer is None:
            return []
        return consumer(tool_call_id)
