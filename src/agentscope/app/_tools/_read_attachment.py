# -*- coding: utf-8 -*-
"""Read stored attachment content from app-level attachment storage."""

from __future__ import annotations

import base64
import json
from typing import Any

from pydantic import Field

from ...message import TextBlock, ToolResultState
from ...permission import PermissionBehavior, PermissionContext, PermissionDecision
from ...tool import ParamsBase, ToolBase, ToolChunk
from .._service import AttachmentStore


class _ReadAttachmentParams(ParamsBase):
    attachment: str = Field(
        description="Attachment URI or public attachment URL to read.",
        min_length=1,
    )
    max_chars: int = Field(
        default=20000,
        ge=1,
        le=200000,
        description="Maximum number of decoded text characters to return.",
    )


class ReadAttachment(ToolBase):
    """Read one attachment from storage."""

    name = "ReadAttachment"
    description = (
        "Read the content of an attachment from attachment storage. "
        "Text attachments are returned as text; binary attachments are "
        "returned as base64."
    )
    input_schema: dict[str, Any] = _ReadAttachmentParams.model_json_schema()
    is_concurrency_safe = True
    is_read_only = True
    is_state_injected = False
    is_external_tool = False
    is_mcp = False
    mcp_name: str | None = None

    def __init__(self, *, attachment_store: AttachmentStore) -> None:
        super().__init__()
        self._attachment_store = attachment_store

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context: PermissionContext,
    ) -> PermissionDecision:
        del tool_input, context
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="Reading attachments is allowed.",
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

    async def call(
        self,
        attachment: str,
        max_chars: int = 20000,
    ) -> ToolChunk:
        parsed = self._attachment_store.parse_attachment_reference(attachment)
        if parsed is None:
            return self._result(
                {"attachment": attachment, "error": "Attachment reference is invalid."},
                state=ToolResultState.ERROR,
            )
        session_id, message_id, attachment_name = parsed
        payload = await self._attachment_store.read_attachment_bytes(
            session_id=session_id,
            message_id=message_id,
            attachment_name=attachment_name,
        )
        media_type = self._attachment_store.guess_media_type(attachment_name)
        try:
            text = payload.decode("utf-8")
            truncated = len(text) > max_chars
            if truncated:
                text = text[:max_chars]
            return self._result(
                {
                    "attachment": attachment,
                    "filename": attachment_name,
                    "media_type": media_type,
                    "encoding": "utf-8",
                    "truncated": truncated,
                    "content": text,
                },
            )
        except UnicodeDecodeError:
            encoded = base64.b64encode(payload).decode("ascii")
            truncated = len(encoded) > max_chars
            if truncated:
                encoded = encoded[:max_chars]
            return self._result(
                {
                    "attachment": attachment,
                    "filename": attachment_name,
                    "media_type": media_type,
                    "encoding": "base64",
                    "truncated": truncated,
                    "content": encoded,
                },
            )
