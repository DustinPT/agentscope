# -*- coding: utf-8 -*-
"""The local workspace manager."""

from __future__ import annotations

import asyncio
import os
import time

from ..._logging import logger
from ...workspace import AgentWorkspaceContext, LocalWorkspace, WorkspaceBase
from ._base import IsolationPolicy, WorkspaceManagerBase
from ._runtime_state import WorkspaceRuntimeEntry, WorkspaceRuntimeState


class LocalWorkspaceManager(WorkspaceManagerBase):
    """Manage local workspaces with async initialization and TTL eviction."""

    def __init__(
        self,
        basedir: str,
        *,
        isolation: IsolationPolicy = IsolationPolicy.PER_AGENT,
        default_mcps: list | None = None,
        skill_paths: list[str] | None = None,
        ttl: float = 3600.0,
    ) -> None:
        self._basedir = os.path.abspath(basedir)
        self._default_mcps = default_mcps or []
        self._skill_paths = skill_paths or []
        self._ttl = ttl
        self._cache: dict[str, WorkspaceRuntimeEntry] = {}
        self._lock = asyncio.Lock()
        super().__init__(isolation=isolation)

    def _pop_expired(self, now: float) -> list[WorkspaceRuntimeEntry]:
        """Pop every cache entry whose last-access exceeds ``ttl``."""
        expired_ids = [
            wid
            for wid, entry in self._cache.items()
            if now - entry.last_access_monotonic > self._ttl
        ]
        return [self._cache.pop(wid) for wid in expired_ids]

    async def _build_workspace(
        self,
        workspace_id: str,
        user_id: str,
        agent_id: str,
    ) -> WorkspaceBase:
        del user_id, agent_id
        workdir = os.path.join(self._basedir, workspace_id)
        return LocalWorkspace(workspace_id=workspace_id, workdir=workdir)

    async def _workspace_requires_refresh(
        self,
        entry: WorkspaceRuntimeEntry,
        *,
        workspace_id: str,
        user_id: str,
        agent_id: str,
    ) -> bool:
        del entry, workspace_id, user_id, agent_id
        return False

    def _start_initialize(
        self,
        workspace_id: str,
        entry: WorkspaceRuntimeEntry,
        *,
        reconnecting: bool = False,
    ) -> None:
        if entry.init_task is not None and not entry.init_task.done():
            return
        entry.ready_event.clear()
        if reconnecting and entry.state.last_ready_at is not None:
            entry.state.mark_reconnecting(entry.state.last_error)
        else:
            entry.state.mark_attempt(status="initializing")
        entry.init_task = asyncio.create_task(
            self._initialize_entry(workspace_id, entry),
            name=f"workspace-init:{workspace_id}",
        )

    async def _initialize_entry(
        self,
        workspace_id: str,
        entry: WorkspaceRuntimeEntry,
    ) -> None:
        try:
            await entry.workspace.initialize()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "Failed to initialize workspace %s",
                workspace_id,
            )
            entry.state.mark_degraded(str(exc))
            entry.ready_event.set()
            return

        entry.state.mark_ready()
        entry.ready_event.set()

    def _build_view(
        self,
        entry: WorkspaceRuntimeEntry,
        agent_id: str,
    ) -> AgentWorkspaceContext:
        return AgentWorkspaceContext(
            entry.workspace,
            agent_id,
            manager=self,
        )

    async def get_workspace(
        self,
        user_id: str,
        agent_id: str,
        session_id: str,
        workspace_id: str | None,
    ) -> AgentWorkspaceContext:
        if workspace_id is None:
            workspace_id = await self.assign_workspace_id(
                user_id=user_id,
                agent_id=agent_id,
                session_id=session_id,
            )

        async with self._lock:
            now = time.monotonic()
            expired = self._pop_expired(now)
            cached = self._cache.get(workspace_id)
            if cached is not None:
                if await self._workspace_requires_refresh(
                    cached,
                    workspace_id=workspace_id,
                    user_id=user_id,
                    agent_id=agent_id,
                ):
                    self._cache.pop(workspace_id, None)
                    expired.append(cached)
                    cached = None
                else:
                    cached.last_access_monotonic = now
                    if cached.state.status in {"degraded", "reconnecting"}:
                        self._start_initialize(
                            workspace_id,
                            cached,
                            reconnecting=True,
                        )

        if expired:
            await asyncio.gather(
                *(self._safe_close_entry(entry) for entry in expired),
                return_exceptions=True,
            )

        if cached is not None:
            return self._build_view(cached, agent_id)

        async with self._lock:
            cached = self._cache.get(workspace_id)
            if cached is None:
                workspace = await self._build_workspace(
                    workspace_id,
                    user_id,
                    agent_id,
                )
                cached = WorkspaceRuntimeEntry(
                    workspace=workspace,
                    last_access_monotonic=time.monotonic(),
                )
                self._cache[workspace_id] = cached
                self._start_initialize(workspace_id, cached)
            else:
                cached.last_access_monotonic = time.monotonic()
                if cached.state.status in {"degraded", "reconnecting"}:
                    self._start_initialize(
                        workspace_id,
                        cached,
                        reconnecting=True,
                    )
            return self._build_view(cached, agent_id)

    async def get_runtime_state(
        self,
        workspace_id: str,
    ) -> WorkspaceRuntimeState:
        async with self._lock:
            entry = self._cache.get(workspace_id)
            if entry is None:
                state = WorkspaceRuntimeState()
                state.mark_degraded("Workspace is not initialized.")
                return state
            return entry.state

    async def wait_until_ready(
        self,
        workspace_id: str,
        *,
        timeout: float | None = None,
        require_workspace: bool = False,
    ) -> WorkspaceRuntimeState:
        async with self._lock:
            entry = self._cache.get(workspace_id)
            if entry is None:
                state = WorkspaceRuntimeState()
                state.mark_degraded("Workspace is not initialized.")
                return state
            if not entry.state.workspace_available:
                self._start_initialize(
                    workspace_id,
                    entry,
                    reconnecting=entry.state.last_ready_at is not None,
                )
            event = entry.ready_event

        try:
            if timeout is None:
                await event.wait()
            else:
                await asyncio.wait_for(event.wait(), timeout)
        except asyncio.TimeoutError:
            return await self.get_runtime_state(workspace_id)

        state = await self.get_runtime_state(workspace_id)
        if require_workspace and not state.workspace_available:
            return state
        return state

    async def close(self, workspace_id: str) -> None:
        """Close and evict a single workspace from the cache."""
        async with self._lock:
            entry = self._cache.pop(workspace_id, None)
        if entry is None:
            return
        await self._safe_close_entry(entry)

    async def close_all(self) -> None:
        """Close every cached workspace in parallel."""
        async with self._lock:
            entries = list(self._cache.values())
            self._cache.clear()
        if not entries:
            return
        await asyncio.gather(
            *(self._safe_close_entry(entry) for entry in entries),
            return_exceptions=True,
        )

    async def _safe_close_entry(self, entry: WorkspaceRuntimeEntry) -> None:
        """Close one cached entry and swallow shutdown failures."""
        if entry.init_task is not None and not entry.init_task.done():
            entry.init_task.cancel()
            try:
                await entry.init_task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                logger.exception("Workspace init task failed during close")
        await self._safe_close(entry.workspace)

    @staticmethod
    async def _safe_close(ws: WorkspaceBase) -> None:
        """Close a workspace, logging any failure instead of raising."""
        try:
            await ws.close()
        except Exception:  # noqa: BLE001
            logger.exception(
                "Failed to close workspace %s",
                ws.workspace_id,
            )
