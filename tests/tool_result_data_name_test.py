# -*- coding: utf-8 -*-
"""Focused regressions for tool-result data block reconstruction."""

from unittest import IsolatedAsyncioTestCase

from agentscope.event import ToolResultDataDeltaEvent, ToolResultStartEvent
from agentscope.message import DataBlock, Msg, ToolResultBlock


class ToolResultDataNameTest(IsolatedAsyncioTestCase):
    """Verify tool-result data events preserve filenames."""

    async def test_append_event_preserves_data_block_name(self) -> None:
        """Rebuilt tool-result blocks should keep the original data-block name."""
        msg = Msg(
            id="reply-1",
            name="Friday",
            role="assistant",
            content=[],
        )
        msg.append_event(
            ToolResultStartEvent(
                reply_id="reply-1",
                tool_call_id="tool-1",
                tool_call_name="Read",
            ),
        )
        msg.append_event(
            ToolResultDataDeltaEvent(
                reply_id="reply-1",
                tool_call_id="tool-1",
                block_id="block-1",
                media_type="image/png",
                name="retdata-home.png",
                url="attachment://session-1/message-1/retdata-home.png",
            ),
        )

        result_block = msg.content[0]
        self.assertIsInstance(result_block, ToolResultBlock)
        data_block = result_block.output[0]
        self.assertIsInstance(data_block, DataBlock)
        self.assertEqual(data_block.name, "retdata-home.png")
