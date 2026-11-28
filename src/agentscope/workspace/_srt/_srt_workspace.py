# -*- coding: utf-8 -*-
"""SRT-backed local workspace."""

from __future__ import annotations

import asyncio
import os
import shutil
from typing import Any

from .._local_workspace import LocalWorkspace
from .._utils import DEFAULT_WORKSPACE_INSTRUCTIONS
from ._srt_backend import SRTBackend

_REMOVED_LEGACY_MCP_ATTRS = frozenset(
    {
        "list_mcps",
        "add_mcp",
        "remove_mcp",
        "reconnect_mcp",
        "_list_agent_mcps",
        "_add_agent_mcp",
        "_remove_agent_mcp",
        "_reconnect_agent_mcp",
    },
)


class SRTWorkspace(LocalWorkspace):
    """Local workspace whose builtin tools and stdio MCPs run under SRT."""

    def __init__(
        self,
        *,
        workdir: str,
        srt_settings_path: str,
        workspace_id: str | None = None,
        instructions: str = DEFAULT_WORKSPACE_INSTRUCTIONS,
        srt_executable: str = "srt",
        startup_timeout: float = 30.0,
    ) -> None:
        super().__init__(
            workdir=workdir,
            workspace_id=workspace_id,
            instructions=instructions,
        )
        self.instructions = instructions.format(
            backend="SRT-based local sandbox",
            workdir=self.workdir,
        )
        self.srt_settings_path = os.path.abspath(srt_settings_path)
        self.srt_executable = srt_executable
        self.startup_timeout = startup_timeout
        self._backend = None
        self._node_executable: str | None = None
        self._sandbox_runtime_module_path: str | None = None
        self._bridge_path = os.path.join(
            os.path.dirname(__file__),
            "_sandbox_runtime_bridge.mjs",
        )

    def __getattribute__(self, name: str) -> Any:
        """Hide legacy direct-MCP methods inherited from LocalWorkspace."""
        if name in _REMOVED_LEGACY_MCP_ATTRS:
            raise AttributeError(
                f"{type(self).__name__} no longer exposes {name}(). "
                "Use the session-scoped mcporter flow instead.",
            )
        return super().__getattribute__(name)

    async def initialize(self) -> None:
        """Initialize the SRT-backed builtin-tool backend."""
        if self.is_alive:
            return

        os.makedirs(self.workdir, exist_ok=True)
        for subdir in ("agents", "sessions", "data", "projects", "scratch"):
            os.makedirs(os.path.join(self.workdir, subdir), exist_ok=True)

        if not os.path.isfile(self.srt_settings_path):
            raise FileNotFoundError(
                f"SRT settings file not found: {self.srt_settings_path}",
            )
        if not os.path.isfile(self._bridge_path):
            raise FileNotFoundError(
                f"SRT sandbox bridge file not found: {self._bridge_path}",
            )

        self._node_executable = _resolve_node_executable()
        srt_executable = _resolve_srt_executable(self.srt_executable)
        self._sandbox_runtime_module_path = _resolve_sandbox_runtime_module_path(
            srt_executable,
        )
        self._backend = SRTBackend(
            workdir=self.workdir,
            srt_settings_path=self.srt_settings_path,
            node_executable=self._node_executable,
            sandbox_runtime_module_path=self._sandbox_runtime_module_path,
            bridge_path=self._bridge_path,
            timeout=self.startup_timeout,
        )
        self.is_alive = True

    async def reset(self) -> None:
        """Reset persisted workspace state while keeping the backend alive."""
        await super().reset()

    async def is_runtime_healthy(self) -> bool:
        """Return whether the SRT backend is initialized."""
        return self.is_alive and isinstance(self._backend, SRTBackend)

    async def close(self) -> None:
        """Release backend resources."""
        if isinstance(self._backend, SRTBackend):
            try:
                await self._backend.aclose()
            except Exception:
                pass

        self._backend = None
        self.is_alive = False

    def consume_tool_call_violations(
        self,
        tool_call_id: str,
    ) -> list[dict[str, Any]]:
        """Return and clear cached sandbox violations for one tool call."""
        if not isinstance(self._backend, SRTBackend):
            return []
        return self._backend.consume_tool_call_violations(tool_call_id)


def _resolve_srt_executable(executable: str) -> str:
    """Resolve an SRT executable path or raise a clear error."""
    if os.path.isabs(executable):
        if os.path.isfile(executable) and os.access(executable, os.X_OK):
            return executable
        raise FileNotFoundError(f"SRT executable not found or not executable: {executable}")

    resolved = shutil.which(executable)
    if resolved:
        return resolved
    raise FileNotFoundError(
        f"SRT executable {executable!r} not found in PATH. "
        "Install @anthropic-ai/sandbox-runtime first.",
    )


def _resolve_node_executable() -> str:
    """Resolve a Node.js executable path or raise a clear error."""
    resolved = shutil.which("node")
    if resolved:
        return resolved
    raise FileNotFoundError(
        "Node.js executable 'node' not found in PATH. "
        "Install Node.js to use SRT sandbox bridge execution.",
    )


def _resolve_sandbox_runtime_module_path(srt_executable: str) -> str:
    """Resolve the sandbox-runtime dist/index.js path from the SRT CLI."""
    cli_path = os.path.realpath(srt_executable)
    package_root = os.path.dirname(os.path.dirname(cli_path))
    module_path = os.path.join(package_root, "dist", "index.js")
    if os.path.isfile(module_path):
        return module_path
    raise FileNotFoundError(
        f"sandbox-runtime module not found next to SRT executable: {module_path}",
    )
