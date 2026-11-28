# -*- coding: utf-8 -*-
"""Toolkit assembly for an (agent, session) pair."""
from typing import Any, TYPE_CHECKING

from .._manager import (
    BackgroundTaskManager,
    SchedulerManager,
)
from ..message_bus import MessageBus
from .._tools import (
    AgentCreate,
    CallMCPTool,
    ConfirmToolCalls,
    CreateTestSession,
    DownloadAttachment,
    ImportAgentPackage,
    InterruptSession,
    ReadAttachment,
    ReadMCPToolSchema,
    RequestSandboxAccess,
    Skill,
    SendSessionHint,
    SendSessionMessage,
    SendMessage,
    ListAgents,
    Subagent,
    SubagentFork,
    InterruptAgent,
    WaitAgent,  # noqa: F401  # 暂时不挂载，保留工具实现
    SubmitExternalResults,
    TeamCreate,
    TeamDelete,
    TeamSay,
    UseMCP,
    WaitNewMessages,
)
from .._types import AgentToolFactory, SubAgentTemplate
from ..storage import AgentRecord, SessionRecord, SessionSource, StorageBase
from .._manager import ChatRunRegistry
from ...middleware import MiddlewareBase
from ...tool import (
    AskUser,
    Bash,
    RequestSecret,
    TaskCreate,
    TaskGet,
    TaskList,
    ToolBase,
    TaskUpdate,
    Toolkit,
)
from ...workspace import AgentWorkspaceContext, WorkspaceBase
from ...workspace._srt._srt_workspace import SRTWorkspace
from ._attachment_store import AttachmentStore

if TYPE_CHECKING:
    from ._agent_asset_store import AgentAssetStore
    from ._chat import ChatService
    from ._fixed_mcp_catalog import FixedMCPCatalog
    from ._fixed_skill_catalog import FixedSkillCatalog
    from ._session_mcporter import SessionMcporter


async def get_toolkit(
    *,
    storage: StorageBase,
    workspace: AgentWorkspaceContext,
    scheduler_manager: SchedulerManager,
    background_task_manager: BackgroundTaskManager,
    message_bus: MessageBus,
    middlewares: list[MiddlewareBase],
    chat_service: "ChatService",
    chat_run_registry: ChatRunRegistry,
    user_id: str,
    agent_record: AgentRecord,
    session_record: SessionRecord,
    agent_asset_store: "AgentAssetStore | None" = None,
    fixed_mcp_catalog: "FixedMCPCatalog | None" = None,
    fixed_skill_catalog: "FixedSkillCatalog | None" = None,
    session_mcporter: "SessionMcporter | None" = None,
    extra_factory: AgentToolFactory | None = None,
    sub_agent_templates: dict[str, SubAgentTemplate] | None = None,
    channel_tools: list[ToolBase] | None = None,
    max_active_subagents: int = 8,
) -> Toolkit:
    """Assemble the complete :class:`Toolkit` for one chat turn.

    Tool sources (in attachment order):

    1. Workspace builtins (Bash / Read / Write / Grep / …)
    2. Planning tools (:class:`TaskCreate` / :class:`TaskList` /
       :class:`TaskGet` / :class:`TaskUpdate`)
    3. Schedule control (:class:`ScheduleCreate` / :class:`ScheduleView`
       / :class:`ScheduleDelete` / :class:`ScheduleList`, from
       :meth:`SchedulerManager.list_tools`). Only attached when enabled in
       ``react_config.enabled_builtin_tool_groups`` and the session has a
       model configured (Schedule tools need a model to fire new chats
       with).
    4. Team tools — selected inline by ``agent_record.source`` and the
       ``team`` builtin-tool-group switch:
       worker (``"team"``) gets only ``TeamSay``; everyone else gets
       the full leader-side toolset
       (``TeamCreate / AgentCreate / TeamSay / TeamDelete``)
    5. DSH-style subagent tools:
       - control/discovery tools (``send_message`` / ``list_agents`` /
         ``interrupt_agent`` / ``wait_agent``) for delegating agents and
         continuable child sessions;
       - delegation tools (``subagent`` / ``subagent_fork``) only when
         enabled by agent config.
       These are independent of the ``team`` builtin-tool-group switch.
    6. Caller-supplied extras (``extra_factory``)
    7. Channel platform tools — the caller resolves them (once, shared
       with the system-prompt attachment) and passes ``channel_tools``.

    Plus the workspace's skills and MCPs, which become the toolkit's
    ``skills_or_loaders`` and ``mcps`` parameters.

    Args:
        storage (`StorageBase`):
            Application storage backend; needed by team tools to read
            fresh team / session state at call time, and by schedule
            tools.
        workspace (`AgentWorkspaceContext`):
            Pre-resolved per-session workspace (caller resolves it
            via :meth:`WorkspaceManagerBase.get_workspace`). Used here
            for tool / skill / MCP discovery.
        scheduler_manager (`SchedulerManager`):
            Application scheduler. Provides the four schedule tools and
            persists schedules through it.
        background_task_manager (`BackgroundTaskManager`):
            Application background-task registry. Currently unused here;
            kept in the signature for caller compatibility.
        message_bus (`MessageBus`):
            Application message bus; passed to team tools so they can
            push HintBlocks + wakeups when delivering inter-session
            messages.
        middlewares (`list[MiddlewareBase]`):
            The agent middlewares that may provide tools to the agent via the
            `list_tools` interface.
        user_id (`str`):
            Caller user id.
        agent_record (`AgentRecord`):
            Pre-loaded agent record (loaded once by the caller). Its
            ``source`` field determines which team tools are attached.
        session_record (`SessionRecord`):
            Pre-loaded session record (loaded once by the caller).
            Used for the schedule-tool model configuration.
        extra_factory (`AgentToolFactory | None`, optional):
            Async factory invoked once per assembly to produce
            user/session-specific extra tools.
        sub_agent_templates (`dict[str, SubAgentTemplate] | None`, \
optional):
            Sub-agent template registry, keyed by template type.
            Passed to the ``AgentCreate`` tool so it can route to
            the appropriate template when a ``subagent_type`` is
            specified by the leader agent.

    Returns:
        `Toolkit`: Fully populated toolkit (tools + skills + MCPs).
    """
    enabled_builtin_tool_groups = set(
        agent_record.data.react_config.enabled_builtin_tool_groups,
    )
    attachment_store = getattr(chat_service, "_attachment_store", None)
    if attachment_store is None:
        attachment_store = AttachmentStore()

    builtin_tool_groups = {
        "read": {"Glob", "Grep", "Read"},
        "edit": {"Edit", "Write"},
        "terminal": {"Bash"},
        "network": {"WebSearch", "WebFetch"},
    }

    # The general tools running in the workspace.
    tools = []
    for tool in await workspace.list_tools():
        group_name = next(
            (
                name
                for name, tool_names in builtin_tool_groups.items()
                if tool.name in tool_names
            ),
            None,
        )
        if group_name is None or group_name in enabled_builtin_tool_groups:
            if isinstance(tool, Bash):
                tool.configure_secret_context(
                    storage=storage,
                    user_id=user_id,
                    session_id=session_record.id,
                    agent_id=agent_record.id,
                    background_task_manager=background_task_manager,
                )
            tools.append(tool)

    if hasattr(background_task_manager, "list_tools"):
        tools.extend(
            await background_task_manager.list_tools(
                user_id=user_id,
                session_id=session_record.id,
            ),
        )

    if fixed_skill_catalog is not None and fixed_skill_catalog.list_entries():
        tools.append(
            Skill(
                workspace=workspace,
                catalog=fixed_skill_catalog,
            ),
        )
    if fixed_mcp_catalog is not None and session_mcporter is not None:
        tools.extend(
            [
                UseMCP(
                    workspace=workspace,
                    session_mcporter=session_mcporter,
                    catalog=fixed_mcp_catalog,
                ),
                ReadMCPToolSchema(
                    workspace=workspace,
                    session_mcporter=session_mcporter,
                    catalog=fixed_mcp_catalog,
                ),
                CallMCPTool(
                    workspace=workspace,
                    session_mcporter=session_mcporter,
                    catalog=fixed_mcp_catalog,
                ),
            ],
        )
    tools.append(
        ReadAttachment(
            attachment_store=attachment_store,
        ),
    )
    tools.append(
        DownloadAttachment(
            workspace=workspace,
            attachment_store=attachment_store,
        ),
    )

    # Planning tools — always on.
    tools += [TaskCreate(), TaskList(), TaskGet(), TaskUpdate()]

    # AskUser is available by default in top-level web UI sessions and
    # in channel-originated sessions so user-facing conversations can
    # explicitly pause for structured input.
    if (
        (
            session_record.source == SessionSource.USER
            and session_record.parent_session_id is None
        )
        or session_record.source == SessionSource.CHANNEL
    ):
        tools.append(AskUser())
        tools.append(RequestSecret())

    # Schedule control. Requires a model config on this session because
    # ``ScheduleCreate`` records it into new ``ScheduleRecord`` instances.
    if (
        "schedule" in enabled_builtin_tool_groups
        and session_record.config.chat_model_config is not None
    ):
        tools.extend(
            await scheduler_manager.list_tools(
                user_id=user_id,
                agent_id=agent_record.id,
                chat_model_config=session_record.config.chat_model_config,
                fallback_chat_model_config=(
                    session_record.config.fallback_chat_model_config
                ),
            ),
        )

    managed_tool_kwargs: dict[str, Any] = {
        "storage": storage,
        "message_bus": message_bus,
        "chat_service": chat_service,
        "chat_run_registry": chat_run_registry,
        "workspace": workspace,
        "user_id": user_id,
        "session_id": session_record.id,
        "agent_id": agent_record.id,
        "workspace_id": session_record.config.workspace_id,
        "agent_asset_store": agent_asset_store,
    }
    if "agent_management" in enabled_builtin_tool_groups:
        tools.append(ImportAgentPackage(**managed_tool_kwargs))
    if "session_management" in enabled_builtin_tool_groups:
        tools.extend(
            [
                CreateTestSession(**managed_tool_kwargs),
                SendSessionMessage(**managed_tool_kwargs),
                WaitNewMessages(**managed_tool_kwargs),
                ConfirmToolCalls(**managed_tool_kwargs),
                SubmitExternalResults(**managed_tool_kwargs),
                InterruptSession(**managed_tool_kwargs),
            ],
        )

    if (
        session_record.source == SessionSource.SCHEDULE
        and session_record.source_schedule_id is not None
    ):
        source_schedule = await storage.get_schedule(
            user_id,
            session_record.source_schedule_id,
        )
        if source_schedule is not None and source_schedule.data.source_session_id:
            tools.append(SendSessionHint(**managed_tool_kwargs))

    sandbox_type = _detect_sandbox_type(workspace)
    if sandbox_type is not None:
        tools.append(
            RequestSandboxAccess(
                **managed_tool_kwargs,
                sandbox_type=sandbox_type,
            ),
        )

    # Team tools — variant based on ``agent_record.source``. A worker
    # only gets TeamSay (to report back); a user-owned agent always
    # gets the full leader-side toolset. Each tool checks its own
    # preconditions (am I in a team? am I the leader?) at call time
    # against fresh storage, which is why the full set can be attached
    # unconditionally without needing a stale snapshot of team_id.
    team_tool_kwargs: dict[str, Any] = {
        "storage": storage,
        "message_bus": message_bus,
        "user_id": user_id,
        "session_id": session_record.id,
        "agent_id": agent_record.id,
    }
    expose_subagent_controls = (
        agent_record.data.allow_subagent_calls
        or session_record.source == SessionSource.SUBAGENT
    )
    if expose_subagent_controls:
        tools.extend(
            [
                SendMessage(
                    storage=storage,
                    message_bus=message_bus,
                    user_id=user_id,
                    session_id=session_record.id,
                    agent_id=agent_record.id,
                ),
                ListAgents(
                    storage=storage,
                    message_bus=message_bus,
                    user_id=user_id,
                    session_id=session_record.id,
                    agent_id=agent_record.id,
                ),
                InterruptAgent(**managed_tool_kwargs),
                # 暂时取消 wait_agent 的挂载（工具实现仍保留，
                # 需要时取消注释即可恢复）。
                # WaitAgent(**managed_tool_kwargs),
            ],
        )

    if agent_record.data.allow_subagent_calls:
        allowed_subagents: list[dict[str, str]] = []
        for allowed_agent_id in agent_record.data.allowed_subagent_ids:
            allowed_agent = await storage.get_agent(user_id, allowed_agent_id)
            if allowed_agent is None:
                continue
            allowed_subagents.append(
                {
                    "agent_id": allowed_agent.id,
                    "name": allowed_agent.data.name,
                    "description": allowed_agent.data.description,
                },
            )
        tools.extend(
            [
                Subagent(
                    storage=storage,
                    message_bus=message_bus,
                    user_id=user_id,
                    session_id=session_record.id,
                    agent_id=agent_record.id,
                    allowed_subagents=allowed_subagents,
                    max_active_subagents=max_active_subagents,
                ),
                SubagentFork(
                    storage=storage,
                    message_bus=message_bus,
                    user_id=user_id,
                    session_id=session_record.id,
                    agent_id=agent_record.id,
                    allowed_subagents=allowed_subagents,
                    max_active_subagents=max_active_subagents,
                ),
            ],
        )

    if "team" in enabled_builtin_tool_groups and agent_record.source == "team":
        tools.append(TeamSay(**team_tool_kwargs, role="worker"))
    elif "team" in enabled_builtin_tool_groups:
        tools += [
            TeamCreate(**team_tool_kwargs),
            AgentCreate(
                **team_tool_kwargs,
                sub_agent_templates=sub_agent_templates or {},
            ),
            TeamSay(**team_tool_kwargs, role="leader"),
            TeamDelete(**team_tool_kwargs),
        ]

    # Caller-supplied extras.
    if extra_factory is not None:
        tools += await extra_factory(
            user_id,
            agent_record.id,
            session_record.id,
        )
    
    # Tools from middleware
    for mw in middlewares:
        tools.extend(await mw.list_tools())

    # Channel platform tools, resolved once by the caller (also feeds
    # the channel section of the system prompt).
    if channel_tools:
        tools += channel_tools

    return Toolkit(
        tools=tools,
        skills_or_loaders=[],
        mcps=[],
    )


def _detect_sandbox_type(workspace: AgentWorkspaceContext | WorkspaceBase) -> str | None:
    """Return the sandbox type for the current workspace when supported."""
    runtime = workspace.runtime if isinstance(workspace, AgentWorkspaceContext) else workspace
    if isinstance(runtime, SRTWorkspace):
        return "srt"
    return None
