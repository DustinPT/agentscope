# -*- coding: utf-8 -*-
"""Framework-builtin tools wired into team-participating agents.

These tools differ from the workspace-provided builtins (Bash, Read,
Task series, …) in two ways:

1. **Construction depends on app-level resources** — they bind a
   :class:`StorageBase` + :class:`MessageBus` reference plus the
   request-scoped ``user_id`` / ``session_id`` / ``agent_id`` at agent
   assembly time, and call storage / bus directly in their
   ``__call__`` (no intermediate service layer).
2. **Visibility depends only on the agent's source field** —
   ``source='user'`` agents always see the full leader-side toolset
   (``TeamCreate / AgentCreate / TeamSay / TeamDelete``) regardless of
   whether they currently lead a team. Each tool checks the storage
   state at ``__call__`` time and fails clearly if its precondition
   is not met. ``source='team'`` workers only see ``TeamSay``.

   The benefit is that a single chat run can ``TeamCreate`` and then
   ``AgentCreate`` immediately afterward — there is no toolkit
   refresh point because the toolkit never changed; only the
   underlying storage state did, which the next tool reads fresh.

Selection of the right subset by ``agent.source`` happens inline in
:func:`get_toolkit`; there is no separate "team tool factory" helper.
"""
from ._agent_create import AgentCreate, DEFAULT_SUB_AGENT_TEMPLATE
from ._add_knowledge_base_files import AddKnowledgeBaseFiles
from ._channel_context_reset import ChannelContextReset
from ._confirm_tool_calls import ConfirmToolCalls
from ._create_test_session import CreateTestSession
from ._delete_skill_from_library import DeleteSkillFromLibrary
from ._delete_knowledge_base_files import DeleteKnowledgeBaseFiles
from ._download_skill import DownloadSkill
from ._download_attachment import DownloadAttachment
from ._get_knowledge_base_file_chunks import GetKnowledgeBaseFileChunks
from ._import_agent_package import ImportAgentPackage
from ._interrupt_session import InterruptSession
from ._mcp_tools import CallMCPTool, ReadMCPToolSchema, UseMCP
from ._read_attachment import ReadAttachment
from ._refresh_knowledge_base_files import RefreshKnowledgeBaseFiles
from ._request_sandbox_access import RequestSandboxAccess
from ._search_knowledge_base import SearchKnowledgeBase
from ._search_skills import SearchSkills
from ._send_session_hint import SendSessionHint
from ._send_session_message import SendSessionMessage
from ._send_message import SendMessage
from ._skill import Skill
from ._list_agents import ListAgents
from ._subagent import Subagent
from ._subagent_fork import SubagentFork
from ._interrupt_agent import InterruptAgent
from ._submit_external_results import SubmitExternalResults
from ._team_create import TeamCreate
from ._team_delete import TeamDelete
from ._team_say import TeamSay
from ._upload_skill_to_library import UploadSkillToLibrary
from ._wait_agent import WaitAgent
from ._wait_new_messages import WaitNewMessages

__all__ = [
    "AddKnowledgeBaseFiles",
    "AgentCreate",
    "ChannelContextReset",
    "ConfirmToolCalls",
    "CreateTestSession",
    "DEFAULT_SUB_AGENT_TEMPLATE",
    "DeleteKnowledgeBaseFiles",
    "DeleteSkillFromLibrary",
    "DownloadAttachment",
    "DownloadSkill",
    "GetKnowledgeBaseFileChunks",
    "ImportAgentPackage",
    "InterruptSession",
    "CallMCPTool",
    "RefreshKnowledgeBaseFiles",
    "ReadAttachment",
    "ReadMCPToolSchema",
    "RequestSandboxAccess",
    "SearchKnowledgeBase",
    "SearchSkills",
    "SendMessage",
    "Skill",
    "ListAgents",
    "SendSessionHint",
    "SendSessionMessage",
    "Subagent",
    "SubagentFork",
    "InterruptAgent",
    "SubmitExternalResults",
    "TeamCreate",
    "TeamDelete",
    "TeamSay",
    "UseMCP",
    "UploadSkillToLibrary",
    "WaitAgent",
    "WaitNewMessages",
]
