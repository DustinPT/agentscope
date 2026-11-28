# -*- coding: utf-8 -*-
"""Focused regressions for chat-state dehydration reuse."""

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from agentscope.app._manager import ChatRunRegistry
from agentscope.app._service._chat import ChatService
from agentscope.message import Msg
from agentscope.state import AgentState


class _StubWorkspaceManager:
    async def get_workspace(self, *_args, **_kwargs):
        return SimpleNamespace(workdir="/tmp/agentscope-checkpoint-tests")

    def get_default_mcps(self) -> list[object]:
        return []

    def get_default_skill_paths(self) -> list[str]:
        return []


class ChatStateStorageReuseTest(IsolatedAsyncioTestCase):
    """Verify state dehydration can reuse an already-dehydrated reply."""

    async def test_build_state_reuses_predehydrated_reply(self) -> None:
        """The current reply should not be dehydrated twice for state storage."""
        service = ChatService(
            storage=SimpleNamespace(),
            workspace_manager=_StubWorkspaceManager(),
            scheduler_manager=SimpleNamespace(),
            background_task_manager=SimpleNamespace(),
            message_bus=SimpleNamespace(),
            chat_run_registry=ChatRunRegistry(),
        )
        reply = Msg(
            id="reply-1",
            role="assistant",
            name="Friday",
            content=[],
        )
        stored_reply = reply.model_copy(deep=True)
        stored_reply.metadata["stored"] = True
        state = AgentState(
            session_id="session-1",
            reply_id="reply-1",
            context=[reply],
        )
        service._dehydrate_message_for_storage = AsyncMock(
            side_effect=AssertionError("reply should be reused"),
        )

        stored_state = await service._build_state_for_storage(
            state=state,
            workspace=SimpleNamespace(workdir="/tmp/agentscope-checkpoint-tests"),
            session_id="session-1",
            predehydrated_messages={"reply-1": stored_reply},
        )

        self.assertEqual(stored_state.context[0].id, "reply-1")
        self.assertTrue(stored_state.context[0].metadata["stored"])
        service._dehydrate_message_for_storage.assert_not_awaited()
