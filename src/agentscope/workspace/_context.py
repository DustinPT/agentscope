# -*- coding: utf-8 -*-
"""Agent-scoped context over a shared workspace runtime."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..mcp import MCPClient
from ..message import Msg, ToolResultBlock
from ..skill import Skill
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

    async def offload_context(
        self,
        session_id: str,
        msgs: list[Msg],
    ) -> str:
        """Delegate context offload to the shared runtime."""
        return await self.runtime.offload_context(session_id, msgs)

    async def offload_tool_result(
        self,
        session_id: str,
        tool_result: ToolResultBlock,
    ) -> str:
        """Delegate tool-result offload to the shared runtime."""
        return await self.runtime.offload_tool_result(session_id, tool_result)

    def consume_tool_call_violations(
        self,
        tool_call_id: str,
    ) -> list[dict[str, Any]]:
        """Return sandbox violations when the runtime exposes them."""
        consumer = getattr(self.runtime, "consume_tool_call_violations", None)
        if consumer is None:
            return []
        return consumer(tool_call_id)


def _require_runtime_method(
    workspace: AgentWorkspaceContext,
    method_name: str,
):
    method = getattr(workspace.runtime, method_name, None)
    if method is None:
        raise NotImplementedError(
            f"{type(workspace.runtime).__name__} does not implement {method_name}().",
        )
    return method


async def list_agent_mcps(
    workspace: AgentWorkspaceContext,
) -> list[MCPClient]:
    """List MCPs scoped to the current agent namespace."""
    return await _require_runtime_method(
        workspace,
        "_list_agent_mcps",
    )(workspace.agent_id)


async def add_agent_mcp(
    workspace: AgentWorkspaceContext,
    mcp_client: MCPClient,
) -> None:
    """Add one MCP scoped to the current agent namespace."""
    await _require_runtime_method(
        workspace,
        "_add_agent_mcp",
    )(workspace.agent_id, mcp_client)


async def remove_agent_mcp(
    workspace: AgentWorkspaceContext,
    name: str,
) -> None:
    """Remove one MCP scoped to the current agent namespace."""
    await _require_runtime_method(
        workspace,
        "_remove_agent_mcp",
    )(workspace.agent_id, name)


async def reconnect_agent_mcp(
    workspace: AgentWorkspaceContext,
    name: str,
) -> MCPClient:
    """Reconnect one MCP scoped to the current agent namespace."""
    return await _require_runtime_method(
        workspace,
        "_reconnect_agent_mcp",
    )(workspace.agent_id, name)


async def list_agent_skills(
    workspace: AgentWorkspaceContext,
) -> list[Skill]:
    """List skills scoped to the current agent namespace."""
    return await _require_runtime_method(
        workspace,
        "_list_agent_skills",
    )(workspace.agent_id)


async def add_agent_skill(
    workspace: AgentWorkspaceContext,
    skill_path: str,
) -> None:
    """Add one skill scoped to the current agent namespace."""
    await _require_runtime_method(
        workspace,
        "_add_agent_skill",
    )(workspace.agent_id, skill_path)


async def remove_agent_skill(
    workspace: AgentWorkspaceContext,
    name: str,
) -> None:
    """Remove one skill scoped to the current agent namespace."""
    await _require_runtime_method(
        workspace,
        "_remove_agent_skill",
    )(workspace.agent_id, name)


async def has_valid_agent_skill_index(
    workspace: AgentWorkspaceContext,
) -> bool:
    """Return whether the current agent namespace has a usable .skills file."""
    checker = getattr(workspace.runtime, "_agent_has_valid_skill_index", None)
    if checker is None:
        return True
    return await checker(workspace.agent_id)


async def reset_agent_skills_state(
    workspace: AgentWorkspaceContext,
) -> None:
    """Clear skill state for the current agent namespace."""
    resetter = getattr(workspace.runtime, "_reset_agent_skills_state", None)
    if resetter is None:
        return
    await resetter(workspace.agent_id)


async def sync_agent_mcp_asset(
    workspace: AgentWorkspaceContext,
    name: str,
    source_dir: str,
    content_hash: str,
) -> tuple[str, bool]:
    """Sync one MCP asset scoped to the current agent namespace."""
    return await _require_runtime_method(
        workspace,
        "_sync_agent_mcp_asset",
    )(workspace.agent_id, name, source_dir, content_hash)


async def remove_agent_mcp_asset(
    workspace: AgentWorkspaceContext,
    name: str,
) -> None:
    """Remove one MCP asset scoped to the current agent namespace."""
    await _require_runtime_method(
        workspace,
        "_remove_agent_mcp_asset",
    )(workspace.agent_id, name)


async def list_agent_mcp_asset_names(
    workspace: AgentWorkspaceContext,
) -> list[str]:
    """List MCP asset names scoped to the current agent namespace."""
    return await _require_runtime_method(
        workspace,
        "_list_agent_mcp_asset_names",
    )(workspace.agent_id)


def agent_mcp_asset_runtime_dir(
    workspace: AgentWorkspaceContext,
    name: str,
) -> str:
    """Return one MCP asset runtime directory for the current agent."""
    resolver = getattr(workspace.runtime, "_agent_mcps_dir", None)
    if resolver is None:
        raise NotImplementedError(
            f"{type(workspace.runtime).__name__} does not expose _agent_mcps_dir().",
        )
    return workspace.get_backend().join_path(
        resolver(workspace.agent_id),
        name,
    )
