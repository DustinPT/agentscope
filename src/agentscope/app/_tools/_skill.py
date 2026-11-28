# -*- coding: utf-8 -*-
"""Fixed skill reader and installer tool."""

from __future__ import annotations

import json
from typing import Any

from pydantic import Field

from ...message import TextBlock, ToolResultState
from ...permission import PermissionBehavior, PermissionContext, PermissionDecision
from ...tool import ParamsBase, ToolBase, ToolChunk
from ...workspace import AgentWorkspaceContext
from ...workspace._context import (
    add_agent_skill,
    list_agent_skills,
    remove_agent_skill,
)
from .._service._fixed_skill_catalog import FixedSkillCatalog
from .._service._workspace_gate import wait_for_workspace


class _SkillParams(ParamsBase):
    """Input schema for the fixed skill tool."""

    skill: str = Field(
        description="Exact fixed skill name to inspect and install.",
        min_length=1,
    )
    relative_path: str = Field(
        default="SKILL.md",
        description="Relative text file path inside the skill directory to read.",
        min_length=1,
    )


class Skill(ToolBase):
    """Read fixed skill files and install them into the workspace when ready."""

    name = "Skill"
    description = (
        "Read a fixed skill file, usually SKILL.md, and try to install that "
        "skill into the current workspace so it can be used locally."
    )
    input_schema: dict[str, Any] = _SkillParams.model_json_schema()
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
        catalog: FixedSkillCatalog,
    ) -> None:
        super().__init__()
        self._workspace = workspace
        self._catalog = catalog

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context: PermissionContext,
    ) -> PermissionDecision:
        del tool_input, context
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="Reading fixed skills is allowed.",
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
        skill: str,
        relative_path: str = "SKILL.md",
    ) -> ToolChunk:
        try:
            entry, display_path, content = self._catalog.read_file(
                skill,
                relative_path=relative_path,
            )
        except KeyError:
            return self._result(
                {
                    "skill": skill,
                    "error": f"Fixed skill {skill!r} not found.",
                },
                state=ToolResultState.ERROR,
            )
        except (ValueError, FileNotFoundError) as exc:
            return self._result(
                {
                    "skill": skill,
                    "relative_path": relative_path,
                    "error": str(exc),
                },
                state=ToolResultState.ERROR,
            )

        workspace_state = await wait_for_workspace(
            self._workspace,
            require_workspace=False,
        )
        payload: dict[str, object] = {
            "skill": entry.name,
            "relative_path": display_path,
            "content": content,
            "workspace_status": workspace_state.status,
            "workspace_unavailable": not workspace_state.workspace_available,
            "installed": False,
            "cache_hit": None,
        }

        if not workspace_state.workspace_available:
            payload["message"] = (
                workspace_state.last_error
                or "Workspace is not available, so the skill was not installed."
            )
            return self._result(payload)

        installed_by_name = {
            item.name: item
            for item in await list_agent_skills(self._workspace)
        }
        current = installed_by_name.get(entry.name)
        if current is not None and current.content_hash == entry.content_hash:
            payload["installed"] = True
            payload["cache_hit"] = True
            payload["install_dir"] = current.dir
            return self._result(payload)

        try:
            if current is not None:
                await remove_agent_skill(self._workspace, entry.name)
            await add_agent_skill(self._workspace, entry.dir)
            refreshed = {
                item.name: item
                for item in await list_agent_skills(self._workspace)
            }
            installed = refreshed.get(entry.name)
            payload["installed"] = installed is not None
            payload["cache_hit"] = False
            payload["install_dir"] = installed.dir if installed is not None else None
            if installed is None:
                payload["message"] = (
                    "Skill installation finished without a visible installed entry."
                )
            return self._result(payload)
        except Exception as exc:  # noqa: BLE001
            payload["message"] = f"Failed to install skill into workspace: {exc}"
            return self._result(payload)
