# -*- coding: utf-8 -*-
"""Runtime state models for workspace availability."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal

from ...workspace._base import WorkspaceBase


WorkspaceStatus = Literal["initializing", "ready", "degraded", "reconnecting"]


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class WorkspaceCapabilities:
    """Coarse workspace capability flags exposed to tool callers."""

    builtin_tools: bool = False
    skill_install: bool = False
    mcp_install: bool = False


@dataclass
class WorkspaceRuntimeState:
    """Mutable availability snapshot for one workspace runtime."""

    status: WorkspaceStatus = "initializing"
    last_error: str | None = None
    last_ready_at: str | None = None
    last_attempt_at: str | None = None
    workspace_available: bool = False
    capabilities: WorkspaceCapabilities = field(
        default_factory=WorkspaceCapabilities,
    )

    def mark_attempt(self, *, status: WorkspaceStatus | None = None) -> None:
        """Record one initialization or reconnection attempt."""
        self.last_attempt_at = _utcnow_iso()
        if status is not None:
            self.status = status

    def mark_ready(self) -> None:
        """Record a ready runtime."""
        ready_at = _utcnow_iso()
        self.status = "ready"
        self.workspace_available = True
        self.last_error = None
        self.last_ready_at = ready_at
        self.last_attempt_at = ready_at
        self.capabilities = WorkspaceCapabilities(
            builtin_tools=True,
            skill_install=True,
            mcp_install=True,
        )

    def mark_degraded(self, error: str) -> None:
        """Record an unavailable runtime."""
        self.status = "degraded"
        self.workspace_available = False
        self.last_error = error
        self.last_attempt_at = _utcnow_iso()
        self.capabilities = WorkspaceCapabilities()

    def mark_reconnecting(self, error: str | None = None) -> None:
        """Record a reconnecting runtime."""
        self.status = "reconnecting"
        self.workspace_available = False
        self.last_error = error
        self.last_attempt_at = _utcnow_iso()
        self.capabilities = WorkspaceCapabilities()

    def as_dict(self) -> dict[str, object]:
        """Return a stable JSON-serializable snapshot."""
        return {
            "status": self.status,
            "last_error": self.last_error,
            "last_ready_at": self.last_ready_at,
            "last_attempt_at": self.last_attempt_at,
            "workspace_available": self.workspace_available,
            "capabilities": {
                "builtin_tools": self.capabilities.builtin_tools,
                "skill_install": self.capabilities.skill_install,
                "mcp_install": self.capabilities.mcp_install,
            },
        }


@dataclass
class WorkspaceRuntimeEntry:
    """Cached runtime entry tracked by workspace managers."""

    workspace: WorkspaceBase
    state: WorkspaceRuntimeState = field(default_factory=WorkspaceRuntimeState)
    init_task: asyncio.Task | None = None
    ready_event: asyncio.Event = field(default_factory=asyncio.Event)
    last_access_monotonic: float = 0.0
