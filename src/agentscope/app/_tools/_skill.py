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
from ...workspace._runtime_layout import (
    materialize_uploaded_dir,
    runtime_skill_cache_dir,
    runtime_skill_cache_root,
)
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
        "Install a fixed skill into the current workspace when the "
        "workspace is available, then read a fixed skill text file, "
        "usually SKILL.md, from the session's disclosed skill catalog."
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
            entry = self._catalog.get_entry(skill)
            if entry is None:
                raise KeyError(skill)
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

        workspace_state = await self._workspace.wait_until_ready(
            timeout=None,
            require_workspace=False,
        )
        install_result = "skipped"
        install_path: str | None = None
        install_error: str | None = None
        if workspace_state.workspace_available:
            backend = self._workspace.get_backend()
            install_path = runtime_skill_cache_dir(
                backend,
                self._workspace.workdir,
                entry.name,
                entry.content_hash,
            )
            try:
                await backend.ensure_dir(
                    runtime_skill_cache_root(backend, self._workspace.workdir),
                )
                await materialize_uploaded_dir(
                    backend,
                    entry.dir,
                    install_path,
                )
                install_result = "installed"
            except Exception as exc:  # noqa: BLE001
                install_result = "failed"
                install_error = str(exc)

        payload: dict[str, object] = {
            "skill": entry.name,
            "relative_path": display_path,
            "content": content,
            "install_result": install_result,
            "install_path": install_path,
        }
        if install_error:
            payload["install_error"] = install_error
        return self._result(payload)
