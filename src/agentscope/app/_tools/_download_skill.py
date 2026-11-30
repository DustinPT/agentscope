# -*- coding: utf-8 -*-
"""Builtin tool for downloading a skill into the current workspace."""

from __future__ import annotations

import json
from typing import Any

from pydantic import Field

from ...message import TextBlock, ToolResultState
from ...permission import PermissionBehavior, PermissionContext, PermissionDecision
from ...tool import ParamsBase, ToolBase, ToolChunk
from ...workspace._runtime_layout import (
    materialize_uploaded_dir,
    runtime_skill_cache_dir,
    runtime_skill_cache_root,
)
from .._service._skill_library import SkillLibraryService
from ...workspace import WorkspaceBase


class _DownloadSkillParams(ParamsBase):
    """The params of the download skill tool."""

    skill: str = Field(
        description="Exact skill name to download and make available in the current workspace.",
        min_length=1,
    )


class DownloadSkill(ToolBase):
    """Download a user-owned skill as a local directory for inspection."""

    name = "DownloadSkill"
    description = (
        "Download a skill by its exact name so you can read and use it in "
        "the current workspace. Use this after you have identified the "
        "right skill, typically from SearchSkills. The result includes the "
        "local path to the downloaded SKILL.md file."
    )
    input_schema: dict[str, Any] = _DownloadSkillParams.model_json_schema()
    is_concurrency_safe: bool = False
    is_read_only = False
    is_state_injected: bool = False
    is_external_tool: bool = False
    is_mcp: bool = False
    mcp_name: str | None = None

    def __init__(
        self,
        *,
        workspace: WorkspaceBase,
        user_id: str,
        skill_library_service: SkillLibraryService,
    ) -> None:
        super().__init__()
        self._workspace = workspace
        self._user_id = user_id
        self._skill_library_service = skill_library_service

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context: PermissionContext,
    ) -> PermissionDecision:
        del tool_input, context
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="Downloading owned skills is allowed.",
        )

    def _result(
        self,
        payload: dict[str, object],
        *,
        state: ToolResultState = ToolResultState.SUCCESS,
    ) -> ToolChunk:
        """Build a compact JSON result for the agent."""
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
        skill: str,
    ):
        record, local_skill_dir = await self._skill_library_service.get_skill_local_dir(
            user_id=self._user_id,
            skill_name=skill,
        )
        backend = self._workspace.get_backend()
        skills_root = runtime_skill_cache_root(
            backend,
            self._workspace.workdir,
        )
        target_dir = runtime_skill_cache_dir(
            backend,
            self._workspace.workdir,
            record.name,
            record.content_hash,
        )
        skill_md_path = backend.join_path(target_dir, "SKILL.md")

        await backend.ensure_dir(skills_root)
        await materialize_uploaded_dir(
            backend,
            local_skill_dir,
            target_dir,
        )

        return self._result(
            {
                "skill": record.name,
                "skill_md_path": skill_md_path,
                "cached_dir": target_dir,
            },
        )
