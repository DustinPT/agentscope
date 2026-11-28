# -*- coding: utf-8 -*-
"""Fixed skill reader tool."""

from __future__ import annotations

import json
from typing import Any

from pydantic import Field

from ...message import TextBlock, ToolResultState
from ...permission import PermissionBehavior, PermissionContext, PermissionDecision
from ...tool import ParamsBase, ToolBase, ToolChunk
from ...workspace import AgentWorkspaceContext
from .._service._fixed_skill_catalog import FixedSkillCatalog


class _SkillParams(ParamsBase):
    """Input schema for the fixed skill tool."""

    skill: str = Field(
        description="Exact fixed skill name to inspect.",
        min_length=1,
    )
    relative_path: str = Field(
        default="SKILL.md",
        description="Relative text file path inside the skill directory to read.",
        min_length=1,
    )


class Skill(ToolBase):
    """Read fixed skill files disclosed to the current session."""

    name = "Skill"
    description = (
        "Read a fixed skill file, usually SKILL.md, from the current "
        "session's disclosed skill catalog."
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
        del workspace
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

        payload: dict[str, object] = {
            "skill": entry.name,
            "relative_path": display_path,
            "content": content,
            "source": entry.source,
            "content_hash": entry.content_hash,
        }
        return self._result(payload)
