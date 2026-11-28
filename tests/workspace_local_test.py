# -*- coding: utf-8 -*-
# pylint: disable=protected-access
"""Test cases for LocalWorkspace."""
import json
import os
import tempfile
from typing import Any
from unittest.async_case import IsolatedAsyncioTestCase

import aiofiles
from utils import AnyString, MockModel
from agentscope.agent import Agent
from agentscope.app._service import AttachmentStore, SessionOffloader
from agentscope.model import ChatResponse, StructuredResponse
from agentscope.state import AgentState
from agentscope.tool import Toolkit, ToolBase, ToolChunk
from agentscope.permission import PermissionDecision, PermissionBehavior
from agentscope.workspace import LocalWorkspace
from agentscope.message import (
    UserMsg,
    DataBlock,
    Base64Source,
    TextBlock,
    ToolResultState,
    ToolCallBlock,
)


class _LongResultTool(ToolBase):
    """A mock tool that returns a long text result plus a DataBlock."""

    name: str = "long_result_tool"
    description: str = "A tool that returns a long string."
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {},
        "required": [],
    }
    is_concurrency_safe: bool = True
    is_read_only: bool = True
    is_external_tool: bool = False
    is_mcp: bool = False

    async def check_permissions(
        self,
        *_args: Any,
        **_kwargs: Any,
    ) -> PermissionDecision:
        """Always allow."""
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            decision_reason="Mock tool always allows",
            message="Mock tool always allows",
        )

    async def __call__(self, **_kwargs: Any) -> ToolChunk:
        """Return a long string result followed by a base64 data block, so we
        can also verify base64 data offloading."""
        return ToolChunk(
            content=[
                TextBlock(text="0" * 60000),
                DataBlock(
                    name="fake_image.png",
                    source=Base64Source(
                        data="AAECAwQF",
                        media_type="image/png",
                    ),
                ),
            ],
            state=ToolResultState.SUCCESS,
        )


class TestLocalWorkspacePublicSurface(IsolatedAsyncioTestCase):
    """LocalWorkspace should no longer expose offload methods."""

    async def asyncSetUp(self) -> None:
        """Set up test fixtures."""
        # pylint: disable=consider-using-with
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace = LocalWorkspace(workdir=self.temp_dir.name)

    async def asyncTearDown(self) -> None:
        """Clean up test fixtures."""
        self.temp_dir.cleanup()

    async def test_workspace_has_no_offload_methods(self) -> None:
        """Offload now belongs to SessionOffloader instead of the workspace."""
        self.assertFalse(hasattr(self.workspace, "offload_context"))
        self.assertFalse(hasattr(self.workspace, "offload_tool_result"))


class TestLocalWorkspaceLegacySurface(IsolatedAsyncioTestCase):
    """Legacy workspace MCP/skill management surface should be gone."""

    async def asyncSetUp(self) -> None:
        """Set up test fixtures."""
        # pylint: disable=consider-using-with
        self.temp_dir = tempfile.TemporaryDirectory()
    async def asyncTearDown(self) -> None:
        """Clean up test fixtures."""
        self.temp_dir.cleanup()

    async def test_workspace_has_no_legacy_management_methods(self) -> None:
        """Workspace no longer owns MCP or skill installation state."""
        workspace = LocalWorkspace(workdir=self.temp_dir.name)
        self.assertFalse(hasattr(workspace, "list_skills"))
        self.assertFalse(hasattr(workspace, "add_skill"))
        self.assertFalse(hasattr(workspace, "remove_skill"))
        self.assertFalse(hasattr(workspace, "_list_agent_mcps"))
        self.assertFalse(hasattr(workspace, "_add_agent_mcp"))
        self.assertFalse(hasattr(workspace, "_remove_agent_mcp"))
        self.assertFalse(hasattr(workspace, "_reconnect_agent_mcp"))
        self.assertFalse(hasattr(workspace, "sync_mcp_asset"))
        self.assertFalse(hasattr(workspace, "remove_mcp_asset"))
        self.assertFalse(hasattr(workspace, "list_mcp_asset_names"))


class TestLocalWorkspaceWithAgent(IsolatedAsyncioTestCase):
    """Test the local workspace class offloading with the agent."""

    async def test_offload_tool_result(self) -> None:
        """Test integration with the agent when offloading tool result.

        This test verifies that:
        1. A long text tool result is preview-truncated in context.
        2. The complete merged text is offloaded to disk when an offloader is
           configured.
        3. The DataBlock remains in the tool result and is not written into the
           offload file.
        """
        with tempfile.TemporaryDirectory() as workdir:
            session_id = "test_session"
            attachment_store = AttachmentStore(
                root_dir=os.path.join(workdir, ".attachments"),
            )
            model = MockModel(stream=False, context_size=1_000_000)
            agent = Agent(
                name="Friday",
                system_prompt="You're a helpful assistant named Friday.",
                model=model,
                toolkit=Toolkit(
                    tools=[_LongResultTool()],
                ),
                offloader=SessionOffloader(
                    session_id=session_id,
                    attachment_store=attachment_store,
                    workspace=LocalWorkspace(
                        workdir=workdir,
                    ),
                ),
                state=AgentState(session_id=session_id),
            )

            model.set_responses(
                mock_responses=[
                    [
                        ChatResponse(
                            content=[
                                ToolCallBlock(
                                    id="1",
                                    name="long_result_tool",
                                    input="{}",
                                ),
                            ],
                            is_last=True,
                        ),
                    ],
                    [
                        ChatResponse(
                            content=[
                                TextBlock(text="End_1."),
                            ],
                            is_last=True,
                        ),
                    ],
                ],
            )

            await agent.reply()

            first_msg = agent.state.context[0].model_dump()
            tool_result_block = first_msg["content"][2]
            offload_uri = tool_result_block["output"][0]["text"].split("'")[1]
            attachment_ref = attachment_store.parse_attachment_reference(
                offload_uri,
            )
            self.assertIsNotNone(attachment_ref)
            assert attachment_ref is not None
            self.assertEqual(attachment_ref[0], session_id)
            self.assertEqual(attachment_ref[2], "tool-result.json")
            offload_path_1 = await attachment_store.resolve_attachment_path(
                session_id=attachment_ref[0],
                message_id=attachment_ref[1],
                attachment_name=attachment_ref[2],
            )
            async with aiofiles.open(offload_path_1, "r", encoding="utf-8") as f:
                offload_content = json.loads(await f.read())

            self.assertEqual(offload_content["id"], "1")
            self.assertEqual(offload_content["name"], "long_result_tool")
            self.assertEqual(offload_content["output"], "0" * 60000)

            # === Assert context content ===
            preview_text = agent._build_tool_result_text_preview("0" * 60000)
            reminder_1 = (
                "\n<<<TRUNCATED>>>\n<system-reminder>The complete content "
                "has been truncated for limited context. You can refer to the "
                f"file in '{offload_uri}' for the complete content if "
                "needed.</system-reminder>"
            )
            self.assertEqual(len(agent.state.context), 1)
            self.assertEqual(first_msg["name"], "Friday")
            self.assertEqual(first_msg["role"], "assistant")
            self.assertIsNone(first_msg["finished_at"])
            self.assertIsNone(first_msg["usage"])
            self.assertIn("context_usage", first_msg["metadata"])

            self.assertEqual(first_msg["content"][0]["type"], "hint")
            tool_call_block = first_msg["content"][1]
            self.assertEqual(
                tool_call_block,
                {
                    "type": "tool_call",
                    "id": "1",
                    "name": "long_result_tool",
                    "input": "{}",
                    "state": "finished",
                    "suggested_rules": [],
                },
            )
            self.assertEqual(tool_result_block["type"], "tool_result")
            self.assertEqual(tool_result_block["id"], "1")
            self.assertEqual(tool_result_block["name"], "long_result_tool")
            self.assertEqual(tool_result_block["state"], "success")
            self.assertEqual(
                tool_result_block["output"][0]["text"],
                preview_text + reminder_1,
            )
            self.assertEqual(
                tool_result_block["output"][1],
                {
                    "type": "data",
                    "id": AnyString(),
                    "source": {
                        "type": "base64",
                        "data": "AAECAwQF",
                        "media_type": "image/png",
                    },
                    "name": "fake_image.png",
                },
            )

            self.assertEqual(first_msg["content"][3]["text"], "End_1.")

    async def test_offload_context(self) -> None:
        """Context compression should offload to attachment storage."""
        with tempfile.TemporaryDirectory() as workdir:
            session_id = "test_session_ctx"
            attachment_store = AttachmentStore(
                root_dir=os.path.join(workdir, ".attachments"),
            )
            model = MockModel(stream=False, context_size=100)
            agent = Agent(
                name="Friday",
                system_prompt="You're Friday.",
                model=model,
                toolkit=Toolkit(),
                offloader=SessionOffloader(
                    session_id=session_id,
                    attachment_store=attachment_store,
                    workspace=LocalWorkspace(workdir=workdir),
                ),
                state=AgentState(session_id=session_id),
            )

            # The mock structured response is reused across both compression
            # calls (same summary fields each time).
            model.set_structured_response(
                StructuredResponse(
                    content={
                        "task_overview": "TASK",
                        "current_state": "STATE",
                        "important_discoveries": "DISCOVERIES",
                        "next_steps": "NEXT",
                        "context_to_preserve": "PRESERVE",
                    },
                ),
            )

            # Each reply yields a single final-text response (no tool calls).
            model.set_responses(
                mock_responses=[
                    ChatResponse(
                        content=[TextBlock(text="End_1.")],
                        is_last=True,
                    ),
                    ChatResponse(
                        content=[TextBlock(text="End_2.")],
                        is_last=True,
                    ),
                ],
            )

            b64_data = "AAECAwQF"
            user_msg_a = UserMsg(
                name="user",
                content=[
                    DataBlock(
                        id="data_block_a",
                        name="fake_image_a.png",
                        source=Base64Source(
                            data=b64_data,
                            media_type="image/png",
                        ),
                    ),
                    TextBlock(id="text_block_a", text="A" * 500),
                ],
                id="msg_a",
                created_at="2026-01-01T00:00:00",
                finished_at="2026-01-01T00:00:00",
            )
            await agent.reply(user_msg_a)
            offload_uri = agent.state.summary.split("to '", 1)[1].split("',", 1)[0]
            attachment_ref = attachment_store.parse_attachment_reference(
                offload_uri,
            )
            self.assertIsNotNone(attachment_ref)
            assert attachment_ref is not None
            self.assertEqual(attachment_ref[0], session_id)
            self.assertEqual(attachment_ref[2], "compressed-context.json")
            offload_path = await attachment_store.resolve_attachment_path(
                session_id=attachment_ref[0],
                message_id=attachment_ref[1],
                attachment_name=attachment_ref[2],
            )
            async with aiofiles.open(offload_path, "r", encoding="utf-8") as f:
                content_after_first = json.loads(await f.read())

            self.assertEqual(
                content_after_first,
                [user_msg_a.model_dump(mode="json")],
            )

            expected_summary = (
                "<system-info>Here is a summary of your previous work\n"
                "# Task Overview\n"
                "TASK\n\n"
                "# Current State\n"
                "STATE\n\n"
                "# Important Discoveries\n"
                "DISCOVERIES\n\n"
                "# Next Steps\n"
                "NEXT\n\n"
                "# Context to Preserve\n"
                "PRESERVE</system-info>\n"
                f"<system-reminder>The compressed context is offloaded "
                f"to '{offload_uri}', you can refer to it when needed."
                f"</system-reminder>"
            )
            self.assertEqual(agent.state.summary, expected_summary)

            assistant_dump = agent.state.context[0].model_dump()
            self.assertEqual(assistant_dump["name"], "Friday")
            self.assertEqual(assistant_dump["role"], "assistant")
            self.assertEqual(assistant_dump["content"][0]["type"], "hint")
            self.assertEqual(assistant_dump["content"][1]["type"], "text")
            self.assertEqual(assistant_dump["content"][1]["text"], "End_1.")


class TestLocalWorkspaceMCPInit(IsolatedAsyncioTestCase):
    """Legacy MCP persistence surface should be removed."""

    async def asyncSetUp(self) -> None:
        """Set up test fixtures."""
        # pylint: disable=consider-using-with
        self.temp_dir = tempfile.TemporaryDirectory()

    async def asyncTearDown(self) -> None:
        """Clean up test fixtures."""
        self.temp_dir.cleanup()

    async def test_workspace_has_no_persisted_mcp_methods(self) -> None:
        """LocalWorkspace no longer loads or stores `.mcp` state."""
        ws = LocalWorkspace(
            workdir=self.temp_dir.name,
            workspace_id="test-workspace",
        )
        self.assertFalse(hasattr(ws, "_load_agent_mcps"))
        self.assertFalse(hasattr(ws, "_save_agent_mcp_file"))
        self.assertFalse(hasattr(ws, "_activate_mcp"))
