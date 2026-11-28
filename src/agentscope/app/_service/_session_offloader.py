# -*- coding: utf-8 -*-
"""Session-scoped offloader backed by attachment storage."""

from __future__ import annotations

import json
import uuid
from typing import Any

from ...message import DataBlock, Msg, ToolResultBlock
from ...workspace import AgentWorkspaceContext
from ._attachment_store import AttachmentStore


class SessionOffloader:
    """Offload context, tool results, and media to attachment storage."""

    def __init__(
        self,
        *,
        session_id: str,
        attachment_store: AttachmentStore,
        workspace: AgentWorkspaceContext,
    ) -> None:
        self._session_id = session_id
        self._attachment_store = attachment_store
        self._workspace = workspace

    async def get_instructions(self) -> str:
        """Return combined workspace and offload instructions."""
        parts: list[str] = []
        workspace_get_instructions = getattr(self._workspace, "get_instructions", None)
        if callable(workspace_get_instructions):
            workspace_instructions = await workspace_get_instructions()
            if workspace_instructions:
                parts.append(workspace_instructions)
        parts.append(
            "When context or large tool outputs are offloaded, they are stored "
            "as attachments. Use `ReadAttachment` to inspect them or "
            "`DownloadAttachment` to copy them into the workspace."
        )
        return "\n\n".join(part for part in parts if part)

    def consume_tool_call_violations(
        self,
        tool_call_id: str,
    ) -> list[dict[str, Any]]:
        """Delegate sandbox violation lookup to the workspace when available."""
        consumer = getattr(self._workspace, "consume_tool_call_violations", None)
        if consumer is None:
            return []
        return consumer(tool_call_id)

    async def _store_json_payload(
        self,
        *,
        message_id_prefix: str,
        file_name: str,
        payload: object,
    ) -> str:
        message_id = f"{message_id_prefix}-{uuid.uuid4().hex}"
        raw = json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        await self._attachment_store.write_attachment_bytes(
            session_id=self._session_id,
            message_id=message_id,
            attachment_name=file_name,
            payload=raw,
        )
        return self._attachment_store.build_attachment_uri(
            session_id=self._session_id,
            message_id=message_id,
            attachment_name=file_name,
        )

    async def offload_context(
        self,
        session_id: str,
        msgs: list[Msg],
    ) -> str:
        """Persist compressed context to attachment storage."""
        del session_id
        return await self._store_json_payload(
            message_id_prefix="offload-context",
            file_name="compressed-context.json",
            payload=[msg.model_dump(mode="json") for msg in msgs],
        )

    async def offload_tool_result(
        self,
        session_id: str,
        tool_result: ToolResultBlock,
    ) -> str:
        """Persist a large tool result to attachment storage."""
        del session_id
        return await self._store_json_payload(
            message_id_prefix="offload-tool-result",
            file_name="tool-result.json",
            payload=tool_result.model_dump(mode="json"),
        )

    async def offload_data_block(self, block: DataBlock) -> DataBlock:
        """Persist one data block to attachment storage and return a URI block."""
        message_id = f"offload-data-{uuid.uuid4().hex}"
        return await self._attachment_store.persist_data_block(
            block,
            session_id=self._session_id,
            message_id=message_id,
        )
