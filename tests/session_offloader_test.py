# -*- coding: utf-8 -*-
"""Tests for attachment-backed SessionOffloader."""

import json
import os
import tempfile
from unittest.async_case import IsolatedAsyncioTestCase

import aiofiles

from agentscope.app._service import AttachmentStore, SessionOffloader
from agentscope.message import TextBlock, ToolResultBlock, ToolResultState, UserMsg
from agentscope.workspace import LocalWorkspace


class SessionOffloaderTest(IsolatedAsyncioTestCase):
    """Verify SessionOffloader writes attachment-backed payloads."""

    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.session_id = "session-1"
        self.attachment_store = AttachmentStore(
            root_dir=os.path.join(self.temp_dir.name, ".attachments"),
        )
        self.offloader = SessionOffloader(
            session_id=self.session_id,
            attachment_store=self.attachment_store,
            workspace=LocalWorkspace(workdir=self.temp_dir.name),
        )

    async def asyncTearDown(self) -> None:
        self.temp_dir.cleanup()

    async def test_offload_context_writes_attachment_json(self) -> None:
        """Compressed context should be stored as one attachment JSON file."""
        message = UserMsg(name="user", content="hello")
        reference = await self.offloader.offload_context(
            self.session_id,
            [message],
        )
        parsed = self.attachment_store.parse_attachment_reference(reference)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed[0], self.session_id)
        self.assertEqual(parsed[2], "compressed-context.json")

        payload_path = await self.attachment_store.resolve_attachment_path(
            session_id=parsed[0],
            message_id=parsed[1],
            attachment_name=parsed[2],
        )
        async with aiofiles.open(payload_path, "r", encoding="utf-8") as f:
            payload = json.loads(await f.read())
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["name"], message.name)
        self.assertEqual(payload[0]["role"], message.role)
        self.assertEqual(payload[0]["content"][0]["text"], "hello")

    async def test_offload_tool_result_writes_attachment_json(self) -> None:
        """Large tool results should be stored as one attachment JSON file."""
        tool_result = ToolResultBlock(
            id="tool-1",
            name="demo_tool",
            output=[TextBlock(text="payload")],
            state=ToolResultState.SUCCESS,
        )
        reference = await self.offloader.offload_tool_result(
            self.session_id,
            tool_result,
        )
        parsed = self.attachment_store.parse_attachment_reference(reference)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed[0], self.session_id)
        self.assertEqual(parsed[2], "tool-result.json")

        payload_path = await self.attachment_store.resolve_attachment_path(
            session_id=parsed[0],
            message_id=parsed[1],
            attachment_name=parsed[2],
        )
        async with aiofiles.open(payload_path, "r", encoding="utf-8") as f:
            payload = json.loads(await f.read())
        self.assertEqual(payload, tool_result.model_dump(mode="json"))
