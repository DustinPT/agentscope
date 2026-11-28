# -*- coding: utf-8 -*-
"""Helpers for stable workspace-dependent tool behavior."""

from __future__ import annotations

import inspect
import json
from typing import Any

from ...message import TextBlock, ToolResultState
from ...tool import ToolBase, ToolChunk
from ...workspace import AgentWorkspaceContext, WorkspaceBase
from ..workspace_manager._runtime_state import WorkspaceRuntimeState

_DEFAULT_WAIT_TIMEOUT = 2.0


async def wait_for_workspace(
    workspace: AgentWorkspaceContext | WorkspaceBase,
    *,
    timeout: float = _DEFAULT_WAIT_TIMEOUT,
    require_workspace: bool = True,
) -> WorkspaceRuntimeState:
    """Return the current workspace state after a short wait."""
    wait_until_ready = getattr(workspace, "wait_until_ready", None)
    if callable(wait_until_ready):
        return await wait_until_ready(
            timeout=timeout,
            require_workspace=require_workspace,
        )
    get_runtime_state = getattr(workspace, "get_runtime_state", None)
    if callable(get_runtime_state):
        return await get_runtime_state()
    state = WorkspaceRuntimeState()
    state.mark_ready()
    return state


def build_workspace_unavailable_payload(
    *,
    tool_name: str,
    state: WorkspaceRuntimeState,
    message: str | None = None,
    retryable: bool | None = None,
) -> dict[str, Any]:
    """Build a stable payload for unavailable workspace-dependent tools."""
    if retryable is None:
        retryable = state.status in {"initializing", "reconnecting"}
    return {
        "tool": tool_name,
        "workspace_unavailable": True,
        "workspace_status": state.status,
        "retryable": retryable,
        "message": message
        or (
            state.last_error
            or "Workspace is not available for this tool call."
        ),
    }


def build_workspace_unavailable_chunk(
    *,
    tool_name: str,
    state: WorkspaceRuntimeState,
    message: str | None = None,
    retryable: bool | None = None,
) -> ToolChunk:
    """Return a ToolChunk describing an unavailable workspace."""
    payload = build_workspace_unavailable_payload(
        tool_name=tool_name,
        state=state,
        message=message,
        retryable=retryable,
    )
    return ToolChunk(
        content=[
            TextBlock(
                text=json.dumps(
                    payload,
                    ensure_ascii=False,
                    indent=2,
                ),
            ),
        ],
        state=ToolResultState.ERROR,
        metadata=payload,
    )


class WorkspaceBoundToolProxy(ToolBase):
    """Stable proxy that gates a workspace-dependent tool at call time."""

    is_concurrency_safe = False
    is_read_only = False
    is_state_injected = False
    is_external_tool = False
    is_mcp = False
    mcp_name: str | None = None

    def __init__(
        self,
        *,
        tool: ToolBase,
        workspace: AgentWorkspaceContext | WorkspaceBase,
        wait_timeout: float = _DEFAULT_WAIT_TIMEOUT,
    ) -> None:
        super().__init__()
        self._tool = tool
        self._workspace = workspace
        self._wait_timeout = wait_timeout
        self.name = tool.name
        self.description = tool.description
        self.input_schema = tool.input_schema
        self.is_concurrency_safe = tool.is_concurrency_safe
        self.is_read_only = tool.is_read_only
        self.is_state_injected = tool.is_state_injected
        self.is_external_tool = tool.is_external_tool
        self.is_mcp = tool.is_mcp
        self.mcp_name = tool.mcp_name

    async def check_permissions(self, tool_input, context):
        return await self._tool.check_permissions(tool_input, context)

    async def check_read_only(self, tool_input: dict[str, Any]) -> bool:
        return await self._tool.check_read_only(tool_input)

    async def call(self, **kwargs: Any):
        state = await wait_for_workspace(
            self._workspace,
            timeout=self._wait_timeout,
            require_workspace=True,
        )
        if not state.workspace_available:
            yield build_workspace_unavailable_chunk(
                tool_name=self.name,
                state=state,
            )
            return

        result = await self._tool(**kwargs)
        if inspect.isasyncgen(result):
            async for chunk in result:
                yield chunk
            return
        yield result
