# -*- coding: utf-8 -*-
"""Download one stored attachment into the current workspace."""

from __future__ import annotations

import json
from typing import Any

from pydantic import Field

from ...message import TextBlock, ToolResultState
from ...permission import PermissionBehavior, PermissionContext, PermissionDecision
from ...tool import ParamsBase, ToolBase, ToolChunk
from ...workspace import AgentWorkspaceContext
from .._service import AttachmentStore
from .._service._workspace_gate import wait_for_workspace


class _DownloadAttachmentParams(ParamsBase):
    """Input schema for DownloadAttachment."""

    attachment: str = Field(
        description=(
            "Attachment URI or public attachment URL to download into the current workspace."
        ),
        min_length=1,
    )
    target_path: str | None = Field(
        default=None,
        description=(
            "Optional workspace-relative target path. Defaults to downloads/attachments/<session>/<message>/<filename>."
        ),
    )


class DownloadAttachment(ToolBase):
    """Copy one stored attachment into the current workspace."""

    name = "DownloadAttachment"
    description = (
        "Download an existing attachment into the current workspace so other "
        "workspace tools can read or process it."
    )
    input_schema: dict[str, Any] = _DownloadAttachmentParams.model_json_schema()
    is_concurrency_safe: bool = False
    is_read_only = False
    is_state_injected: bool = False
    is_external_tool: bool = False
    is_mcp: bool = False
    mcp_name: str | None = None

    def __init__(
        self,
        *,
        workspace: AgentWorkspaceContext,
        attachment_store: AttachmentStore,
    ) -> None:
        super().__init__()
        self._workspace = workspace
        self._attachment_store = attachment_store

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context: PermissionContext,
    ) -> PermissionDecision:
        del tool_input, context
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="Downloading attachments is allowed.",
        )

    @staticmethod
    def _result(
        payload: dict[str, object],
        *,
        state: ToolResultState = ToolResultState.SUCCESS,
    ) -> ToolChunk:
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
            state=state,
            metadata=payload,
        )

    async def call(
        self,
        attachment: str,
        target_path: str | None = None,
    ) -> ToolChunk:
        parsed = self._attachment_store.parse_attachment_reference(attachment)
        if parsed is None:
            return self._result(
                {
                    "attachment": attachment,
                    "error": "Attachment reference is invalid.",
                },
                state=ToolResultState.ERROR,
            )

        session_id, message_id, attachment_name = parsed
        workspace_state = await wait_for_workspace(
            self._workspace,
            require_workspace=False,
        )
        if not workspace_state.workspace_available:
            return self._result(
                {
                    "attachment": attachment,
                    "workspace_status": workspace_state.status,
                    "workspace_unavailable": True,
                    "message": (
                        workspace_state.last_error
                        or "Workspace is not available, so the attachment was not downloaded."
                    ),
                },
            )

        payload = await self._attachment_store.read_attachment_bytes(
            session_id=session_id,
            message_id=message_id,
            attachment_name=attachment_name,
        )
        backend = self._workspace.get_backend()
        resolved_target = target_path or backend.join_path(
            self._workspace.workdir,
            "downloads",
            "attachments",
            session_id,
            message_id,
            attachment_name,
        )
        await backend.ensure_dir(backend.dirname(resolved_target))
        cache_hit = False
        if await backend.file_exists(resolved_target):
            existing = await backend.read_file(resolved_target)
            cache_hit = existing == payload
        if not cache_hit:
            await backend.write_file(resolved_target, payload)

        return self._result(
            {
                "attachment": attachment,
                "filename": attachment_name,
                "workspace_path": resolved_target,
                "cache_hit": cache_hit,
                "workspace_status": workspace_state.status,
                "workspace_unavailable": False,
            },
        )
