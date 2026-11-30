# -*- coding: utf-8 -*-
"""Stable session-level MCP tools backed by mcporter."""

from __future__ import annotations

import json
from typing import Any

from pydantic import Field

from ...message import TextBlock, ToolResultBlock, ToolCallBlock, ToolResultState
from ...permission import PermissionBehavior, PermissionContext, PermissionDecision
from ...state import AgentState
from ...tool import ParamsBase, ToolBase, ToolChunk
from ...workspace import AgentWorkspaceContext
from .._service._fixed_mcp_catalog import FixedMCPCatalog
from .._service._session_mcporter import McporterCommandError
from .._service._session_mcporter import SessionMcporter
from .._service._workspace_gate import wait_for_workspace


class _UseMCPParams(ParamsBase):
    mcp: str = Field(
        description="Exact fixed MCP server name to enable for this session.",
        min_length=1,
    )


class _ReadMCPToolSchemaParams(ParamsBase):
    mcp: str = Field(
        description="Exact MCP server name already enabled for this session.",
        min_length=1,
    )
    tool: str = Field(
        description="Exact MCP tool name to inspect before calling it.",
        min_length=1,
    )


class _CallMCPToolParams(ParamsBase):
    mcp: str = Field(
        description="Exact MCP server name already enabled for this session.",
        min_length=1,
    )
    tool: str = Field(
        description="Exact MCP tool name to call.",
        min_length=1,
    )
    arguments: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "JSON object passed to the MCP tool. Call "
            "`read_mcp_tool_schema` first to inspect the required parameters."
        ),
    )


class _BaseSessionMCPTool(ToolBase):
    """Common logic for session-level MCP tools."""

    is_concurrency_safe = False
    is_read_only = False
    is_state_injected = False
    is_external_tool = False
    is_mcp = False
    mcp_name: str | None = None

    def __init__(
        self,
        *,
        workspace: AgentWorkspaceContext,
        session_mcporter: SessionMcporter,
        catalog: FixedMCPCatalog,
    ) -> None:
        super().__init__()
        self._workspace = workspace
        self._session_mcporter = session_mcporter
        self._catalog = catalog

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context: PermissionContext,
    ) -> PermissionDecision:
        del tool_input, context
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="Session MCP management is allowed.",
        )

    @staticmethod
    def _result(
        payload: dict[str, object],
        *,
        state: ToolResultState = ToolResultState.SUCCESS,
    ) -> ToolChunk:
        return ToolChunk(
            content=[TextBlock(text=json.dumps(payload, ensure_ascii=False, indent=2))],
            state=state,
            metadata=payload,
        )

    async def _ensure_workspace(self) -> ToolChunk | None:
        state = await wait_for_workspace(
            self._workspace,
            require_workspace=False,
        )
        if state.workspace_available:
            return None
        return self._result(
            {
                "workspace_unavailable": True,
                "workspace_status": state.status,
                "retryable": state.status in {"initializing", "reconnecting"},
                "message": (
                    state.last_error
                    or "Workspace is not available for MCP tools."
                ),
            },
            state=ToolResultState.ERROR,
        )

    @staticmethod
    def _error_payload(
        base: dict[str, object],
        exc: Exception,
    ) -> dict[str, object]:
        payload = dict(base)
        if isinstance(exc, McporterCommandError):
            payload["error"] = (
                f"mcporter {exc.action} failed with exit code {exc.exit_code}."
            )
            payload["mcporter_action"] = exc.action
            payload["mcporter_exit_code"] = exc.exit_code
            if exc.stdout.strip():
                payload["mcporter_stdout"] = exc.stdout
            if exc.stderr.strip():
                payload["mcporter_stderr"] = exc.stderr
            return payload
        payload["error"] = str(exc)
        return payload


class UseMCP(_BaseSessionMCPTool):
    """Enable one fixed MCP server for the current session."""

    name = "use_mcp"
    description = (
        "Install and enable a fixed MCP server for the current session, then return the "
        "tools it exposes. Before calling one of those tools, use "
        "`read_mcp_tool_schema` to inspect its parameters."
    )
    input_schema: dict[str, Any] = _UseMCPParams.model_json_schema()

    async def call(self, mcp: str) -> ToolChunk:
        unavailable = await self._ensure_workspace()
        if unavailable is not None:
            return unavailable
        if self._catalog.get_entry(mcp) is None:
            return self._result(
                {"mcp": mcp, "error": f"Fixed MCP {mcp!r} not found."},
                state=ToolResultState.ERROR,
            )
        try:
            tools = await self._session_mcporter.use_mcp(mcp)
        except Exception as exc:  # noqa: BLE001
            return self._result(
                self._error_payload({"mcp": mcp}, exc),
                state=ToolResultState.ERROR,
            )
        return self._result(
            {
                "mcp": mcp,
                "tools": [
                    {"name": tool.name, "description": tool.description}
                    for tool in tools
                ],
                "next_step": (
                    "Before the first call to any MCP tool, use "
                    "`read_mcp_tool_schema` to inspect that tool's parameters."
                ),
            },
        )


class ReadMCPToolSchema(_BaseSessionMCPTool):
    """Read one MCP tool schema from the session config."""

    name = "read_mcp_tool_schema"
    description = (
        "Read the JSON schema for one enabled MCP tool before calling it."
    )
    input_schema: dict[str, Any] = _ReadMCPToolSchemaParams.model_json_schema()
    is_read_only = True

    @staticmethod
    def _normalize_schema(schema: dict[str, Any]) -> dict[str, Any]:
        """Remove CLI-only metadata that duplicates JSON schema information."""
        normalized = dict(schema)
        normalized.pop("options", None)
        return normalized

    async def call(self, mcp: str, tool: str) -> ToolChunk:
        unavailable = await self._ensure_workspace()
        if unavailable is not None:
            return unavailable
        try:
            schema = await self._session_mcporter.read_tool_schema(mcp, tool)
        except Exception as exc:  # noqa: BLE001
            return self._result(
                self._error_payload({"mcp": mcp, "tool": tool}, exc),
                state=ToolResultState.ERROR,
            )
        return self._result(
            {
                "mcp": mcp,
                "tool": tool,
                "schema": self._normalize_schema(schema),
            },
        )


class CallMCPTool(_BaseSessionMCPTool):
    """Call one enabled MCP tool through mcporter."""

    name = "call_mcp_tool"
    is_state_injected = True
    description = (
        "Call one tool from an MCP server enabled for this session. "
        "Use `read_mcp_tool_schema` first if you have not inspected that "
        "tool's parameters in this session."
    )
    input_schema: dict[str, Any] = _CallMCPToolParams.model_json_schema()

    @staticmethod
    def _context_has_schema_read(
        agent_state: AgentState | None,
        *,
        mcp: str,
        tool: str,
    ) -> bool:
        """Return whether current agent context contains a successful schema read."""
        if agent_state is None:
            return False

        for msg in reversed(agent_state.context):
            calls_by_id: dict[str, ToolCallBlock] = {}
            for block in msg.get_content_blocks("tool_call"):
                if isinstance(block, ToolCallBlock):
                    calls_by_id[block.id] = block

            for block in msg.get_content_blocks("tool_result"):
                if not isinstance(block, ToolResultBlock):
                    continue
                if block.name != "read_mcp_tool_schema":
                    continue
                if block.state != ToolResultState.SUCCESS:
                    continue
                tool_call = calls_by_id.get(block.id)
                if tool_call is None:
                    continue
                try:
                    payload = json.loads(tool_call.input)
                except Exception:  # noqa: BLE001
                    continue
                if payload.get("mcp") == mcp and payload.get("tool") == tool:
                    return True
        return False

    async def call(
        self,
        mcp: str,
        tool: str,
        arguments: dict[str, Any] | None = None,
        _agent_state: AgentState | None = None,
    ) -> ToolChunk:
        unavailable = await self._ensure_workspace()
        if unavailable is not None:
            return unavailable
        if not self._context_has_schema_read(
            _agent_state,
            mcp=mcp,
            tool=tool,
        ):
            return self._result(
                {
                    "mcp": mcp,
                    "tool": tool,
                    "schema_required": True,
                    "error": (
                        "Call `read_mcp_tool_schema` for this MCP tool before "
                        "calling it so you can inspect the required arguments."
                    ),
                },
                state=ToolResultState.ERROR,
            )
        try:
            raw_output, parsed_output = await self._session_mcporter.call_tool(
                mcp,
                tool,
                arguments or {},
            )
        except Exception as exc:  # noqa: BLE001
            return self._result(
                self._error_payload({"mcp": mcp, "tool": tool}, exc),
                state=ToolResultState.ERROR,
            )
        return self._result(
            {
                "mcp": mcp,
                "tool": tool,
                "output": parsed_output if parsed_output is not None else raw_output,
            },
        )
