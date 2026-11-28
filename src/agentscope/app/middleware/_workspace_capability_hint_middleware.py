# -*- coding: utf-8 -*-
"""Inject stable fixed-skill and MCP capability hints."""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING

from ...event import HintBlockEvent, ReplyStartEvent
from ...message import AssistantMsg, HintBlock
from ...middleware import MiddlewareBase
from .._service._fixed_skill_catalog import FixedSkillCatalog

if TYPE_CHECKING:
    from ...agent import Agent


_MIDDLE_CONTEXT_KEY = "workspace_capability_hint_fingerprint"
_HINT_SOURCE = '{"label": "System", "sublabel": "Workspace Capabilities"}'


class WorkspaceCapabilityHintMiddleware(MiddlewareBase):  # pylint: disable=abstract-method
    """Disclose fixed skills and fixed MCPs independently of runtime state."""

    def __init__(
        self,
        *,
        fixed_skill_catalog: FixedSkillCatalog,
        fixed_mcps: list[tuple[str, str]] | None = None,
    ) -> None:
        self._fixed_skill_catalog = fixed_skill_catalog
        self._fixed_mcps = sorted(fixed_mcps or [], key=lambda item: item[0].lower())
        payload = [
            (
                entry.name,
                entry.description,
                entry.content_hash,
            )
            for entry in self._fixed_skill_catalog.list_entries()
        ] + list(self._fixed_mcps)
        self._fingerprint = sha256(repr(payload).encode("utf-8")).hexdigest()

    def _build_hint_block(self) -> HintBlock | None:
        """Build one capability disclosure block when anything is available."""
        skill_entries = self._fixed_skill_catalog.list_entries()
        if not skill_entries and not self._fixed_mcps:
            return None

        parts: list[str] = ["<system-reminder>"]
        if skill_entries:
            parts.append(
                "Fixed skills are available. Use `Skill` to read the skill "
                "files and let the system install the skill into the current "
                "workspace when the workspace is available."
            )
            parts.append("Fixed skills:")
            for entry in skill_entries:
                parts.append(f"- {entry.name}: {entry.description}")
        if self._fixed_mcps:
            parts.append(
                "Configured MCP servers are available. Use `use_mcp` to enable "
                "one server for this session, `read_mcp_tool_schema` to inspect "
                "a tool schema before the first call, and `call_mcp_tool` to "
                "invoke it after you know the required arguments."
            )
            parts.append("Configured MCP servers:")
            for name, description in self._fixed_mcps:
                parts.append(f"- {name}: {description}")
        parts.append("</system-reminder>")
        return HintBlock(
            hint="\n".join(parts),
            source=_HINT_SOURCE,
        )

    @staticmethod
    def _append_to_current_reply(
        agent: "Agent",
        block: HintBlock,
    ) -> None:
        if agent.state.context:
            last_msg = agent.state.context[-1]
            if (
                last_msg.role == "assistant"
                and last_msg.name == agent.name
                and last_msg.id == agent.state.reply_id
            ):
                last_msg.content.append(block)
                return

        agent.state.context.append(
            AssistantMsg(
                id=agent.state.reply_id,
                name=agent.name,
                content=[block],
            ),
        )

    async def on_reply(
        self,
        agent,
        input_kwargs: dict,
        next_handler,
    ):
        """Inject the capability hint when the stable fingerprint changes."""
        should_inject = (
            agent.state.middle_context.get(_MIDDLE_CONTEXT_KEY)
            != self._fingerprint
        )
        block = self._build_hint_block()
        emitted = False

        async for item in next_handler(**input_kwargs):
            yield item
            if (
                should_inject
                and not emitted
                and block is not None
                and isinstance(item, ReplyStartEvent)
            ):
                emitted = True
                agent.state.middle_context[_MIDDLE_CONTEXT_KEY] = self._fingerprint
                self._append_to_current_reply(agent, block)
                yield HintBlockEvent(
                    reply_id=agent.state.reply_id,
                    block_id=block.id,
                    source=block.source,
                    hint=block.hint,
                )
