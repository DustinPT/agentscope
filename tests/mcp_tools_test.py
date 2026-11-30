# -*- coding: utf-8 -*-
"""Tests for session-level MCP tool diagnostics."""
from unittest.async_case import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from agentscope.app._tools._mcp_tools import CallMCPTool, ReadMCPToolSchema, UseMCP
from agentscope.app._service._session_mcporter import McporterCommandError
from agentscope.message import ToolCallBlock, ToolResultBlock, ToolResultState, AssistantMsg
from agentscope.state import AgentState


class MCPToolsTest(IsolatedAsyncioTestCase):
    """Ensure MCP tools expose mcporter diagnostics on failure."""

    async def test_call_mcp_tool_includes_mcporter_diagnostics(self) -> None:
        """Call tool failures should preserve mcporter stderr/stdout details."""
        session_mcporter = Mock()
        session_mcporter.call_tool = AsyncMock()
        session_mcporter.call_tool.side_effect = McporterCommandError(
            action="call playwright.browser_navigate",
            exit_code=7,
            stdout="partial output",
            stderr="browser launch failed",
        )
        tool = CallMCPTool(
            workspace=object(),
            session_mcporter=session_mcporter,
            catalog=object(),
        )
        tool._ensure_workspace = AsyncMock(return_value=None)  # type: ignore[method-assign]
        agent_state = AgentState(
            session_id="session-1",
            context=[
                AssistantMsg(
                    name="Friday",
                    content=[
                        ToolCallBlock(
                            id="schema-call-1",
                            name="read_mcp_tool_schema",
                            input='{"mcp":"playwright","tool":"browser_navigate"}',
                        ),
                        ToolResultBlock(
                            id="schema-call-1",
                            name="read_mcp_tool_schema",
                            output="ok",
                            state=ToolResultState.SUCCESS,
                        ),
                    ],
                ),
            ],
        )

        chunk = await tool.call(
            mcp="playwright",
            tool="browser_navigate",
            arguments={"url": "https://example.com"},
            _agent_state=agent_state,
        )

        self.assertEqual(chunk.state, ToolResultState.ERROR)
        self.assertEqual(chunk.metadata["mcp"], "playwright")
        self.assertEqual(chunk.metadata["tool"], "browser_navigate")
        self.assertEqual(
            chunk.metadata["error"],
            "mcporter call playwright.browser_navigate failed with exit code 7.",
        )
        self.assertEqual(
            chunk.metadata["mcporter_action"],
            "call playwright.browser_navigate",
        )
        self.assertEqual(chunk.metadata["mcporter_exit_code"], 7)
        self.assertEqual(chunk.metadata["mcporter_stdout"], "partial output")
        self.assertEqual(chunk.metadata["mcporter_stderr"], "browser launch failed")

    async def test_call_mcp_tool_requires_schema_in_context(self) -> None:
        """Call tool should require a schema read before first invocation."""
        session_mcporter = Mock()
        session_mcporter.call_tool = AsyncMock()
        tool = CallMCPTool(
            workspace=object(),
            session_mcporter=session_mcporter,
            catalog=object(),
        )
        tool._ensure_workspace = AsyncMock(return_value=None)  # type: ignore[method-assign]

        chunk = await tool.call(
            mcp="playwright",
            tool="browser_navigate",
            arguments={"url": "https://example.com"},
        )

        self.assertEqual(chunk.state, ToolResultState.ERROR)
        self.assertEqual(chunk.metadata["mcp"], "playwright")
        self.assertEqual(chunk.metadata["tool"], "browser_navigate")
        self.assertTrue(chunk.metadata["schema_required"])
        session_mcporter.call_tool.assert_not_called()

    async def test_call_mcp_tool_uses_existing_context_schema_read(self) -> None:
        """Call tool should accept a prior successful schema read in context."""
        session_mcporter = Mock()
        session_mcporter.call_tool = AsyncMock(return_value=("{}", {}))
        tool = CallMCPTool(
            workspace=object(),
            session_mcporter=session_mcporter,
            catalog=object(),
        )
        tool._ensure_workspace = AsyncMock(return_value=None)  # type: ignore[method-assign]
        agent_state = AgentState(
            session_id="session-1",
            context=[
                AssistantMsg(
                    name="Friday",
                    content=[
                        ToolCallBlock(
                            id="schema-call-1",
                            name="read_mcp_tool_schema",
                            input='{"mcp":"playwright","tool":"browser_navigate"}',
                        ),
                        ToolResultBlock(
                            id="schema-call-1",
                            name="read_mcp_tool_schema",
                            output="ok",
                            state=ToolResultState.SUCCESS,
                        ),
                    ],
                ),
            ],
        )

        chunk = await tool.call(
            mcp="playwright",
            tool="browser_navigate",
            arguments={"url": "https://example.com"},
            _agent_state=agent_state,
        )

        self.assertEqual(chunk.state, ToolResultState.SUCCESS)
        session_mcporter.call_tool.assert_awaited_once()

    async def test_use_mcp_includes_mcporter_diagnostics(self) -> None:
        """Use MCP failures should preserve mcporter stderr details."""
        catalog = Mock()
        catalog.get_entry.return_value = object()
        session_mcporter = Mock()
        session_mcporter.use_mcp = AsyncMock()
        session_mcporter.use_mcp.side_effect = McporterCommandError(
            action="config add playwright",
            exit_code=2,
            stdout="",
            stderr="command not found: npx",
        )
        tool = UseMCP(
            workspace=object(),
            session_mcporter=session_mcporter,
            catalog=catalog,
        )
        tool._ensure_workspace = AsyncMock(return_value=None)  # type: ignore[method-assign]

        chunk = await tool.call(mcp="playwright")

        self.assertEqual(chunk.state, ToolResultState.ERROR)
        self.assertEqual(chunk.metadata["mcp"], "playwright")
        self.assertEqual(
            chunk.metadata["error"],
            "mcporter config add playwright failed with exit code 2.",
        )
        self.assertEqual(chunk.metadata["mcporter_action"], "config add playwright")
        self.assertEqual(chunk.metadata["mcporter_exit_code"], 2)
        self.assertEqual(chunk.metadata["mcporter_stderr"], "command not found: npx")

    async def test_use_mcp_returns_schema_guidance(self) -> None:
        """Use MCP success should tell the model to inspect schema first."""
        catalog = Mock()
        catalog.get_entry.return_value = object()
        session_mcporter = Mock()
        session_mcporter.use_mcp = AsyncMock()
        session_mcporter.use_mcp.return_value = []
        tool = UseMCP(
            workspace=object(),
            session_mcporter=session_mcporter,
            catalog=catalog,
        )
        tool._ensure_workspace = AsyncMock(return_value=None)  # type: ignore[method-assign]

        chunk = await tool.call(mcp="playwright")

        self.assertEqual(chunk.state, ToolResultState.SUCCESS)
        self.assertIn("read_mcp_tool_schema", chunk.metadata["next_step"])

    async def test_read_mcp_tool_schema_omits_cli_options(self) -> None:
        """Schema reads should hide duplicate CLI option metadata."""
        session_mcporter = Mock()
        session_mcporter.read_tool_schema = AsyncMock(
            return_value={
                "name": "add",
                "description": "Return the sum of two integers.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "a": {"type": "integer"},
                        "b": {"type": "integer"},
                    },
                    "required": ["a", "b"],
                },
                "options": [
                    {"property": "a", "cliName": "a"},
                    {"property": "b", "cliName": "b"},
                ],
            },
        )
        tool = ReadMCPToolSchema(
            workspace=object(),
            session_mcporter=session_mcporter,
            catalog=object(),
        )
        tool._ensure_workspace = AsyncMock(return_value=None)  # type: ignore[method-assign]

        chunk = await tool.call(mcp="test_mcp", tool="add")

        self.assertEqual(chunk.state, ToolResultState.SUCCESS)
        self.assertEqual(chunk.metadata["mcp"], "test_mcp")
        self.assertEqual(chunk.metadata["tool"], "add")
        self.assertNotIn("options", chunk.metadata["schema"])
        self.assertEqual(chunk.metadata["schema"]["name"], "add")
