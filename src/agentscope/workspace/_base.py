# -*- coding: utf-8 -*-
"""WorkspaceBase — abstract interface for workspace runtimes.

A workspace runtime owns lifecycle, execution backend, workdir, and
workspace-local builtin tools. Agent-scoped skills, MCPs, assets, and
offload are intentionally handled outside the base interface so the
runtime can stay focused on "where builtin tools run".
"""

import uuid
from abc import abstractmethod
from typing import Self

from ..tool import BackendBase, ToolBase
from ._runtime_layout import ensure_runtime_dirs, runtime_root
from ._utils import DEFAULT_WORKSPACE_DIRS



class WorkspaceBase:
    """Abstract base class for all workspace implementations.

    Subclasses provide concrete behaviour for one execution backend
    (local filesystem, Docker container, E2B sandbox). The base class
    only fixes the lifecycle contract (``initialize`` / ``close`` /
    ``reset``), the ``async with`` protocol, and the builtin-tool
    discovery surface consumed by the workspace manager layer.

    State held on the base class is intentionally minimal:
    ``workspace_id`` (stable identifier, generated if not given) and
    ``is_alive`` (lifecycle flag). All backend-specific state lives on
    the subclass.
    """

    workspace_id: str
    """Unique identifier for this workspace instance."""

    workdir: str
    """Agent-visible root directory for workspace file operations."""

    is_alive: bool
    """If the workspace is still operational."""

    _backend: BackendBase | None
    """Current execution backend for builtin tools."""

    _workspace_dirs: tuple[str, ...] = DEFAULT_WORKSPACE_DIRS
    """Workspace-owned shared directories maintained by all runtimes."""

    @property
    def _glob_helper_path(self) -> str | None:
        """Optional backend-side path to the glob helper script."""
        return None

    def __init__(self, workspace_id: str | None) -> None:
        """Initialize the workspace base instance."""
        self.workspace_id = workspace_id or uuid.uuid4().hex
        self.is_alive = False
        self._backend = None

    # ── lifecycle (developer) ──────────────────────────────────────

    @abstractmethod
    async def initialize(self) -> None:
        """Provision the runtime and make builtin tools usable."""

    @abstractmethod
    async def close(self) -> None:
        """Release all resources and connections."""

    async def reset(self) -> None:
        """Reset the workspace to a clean state.

        Reset returns the runtime to a clean state. Concrete runtimes
        may also clear persisted workspace-local data.

        The default implementation is a no-op. Subclasses with user
        state must override this.
        """

    async def __aenter__(self) -> Self:
        """Context manager support for ``async with``. Calls ``initialize()``
        and returns the workspace instance.
        """
        await self.initialize()
        self.is_alive = True
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Context manager support for ``async with``. Calls ``close()``
        and returns the workspace instance.
        """
        await self.close()
        self.is_alive = False

    # ── instructions ───────────────────────────────────────────────

    @abstractmethod
    async def get_instructions(self) -> str:
        """Workspace-specific system prompt fragment."""

    async def _ensure_workspace_dirs(self) -> None:
        """Create the shared workspace root and standard subdirectories."""
        backend = self.get_backend()
        await backend.ensure_dir(self.workdir)
        for subdir in self._workspace_dirs:
            await backend.ensure_dir(backend.join_path(self.workdir, subdir))
        await ensure_runtime_dirs(backend, self.workdir)

    async def _reset_workspace_dirs(self) -> None:
        """Remove the standard workspace subdirectories."""
        backend = self.get_backend()
        for subdir in self._workspace_dirs:
            await backend.delete_path(backend.join_path(self.workdir, subdir))
        await backend.delete_path(runtime_root(backend, self.workdir))

    # ── builtin-tool discovery ─────────────────────────────────────

    async def list_tools(self) -> list[ToolBase]:
        """Built-in tools scoped to this workspace."""
        from ..tool import (
            Bash,
            Edit,
            Glob,
            Grep,
            Read,
            WebFetch,
            WebSearch,
            Write,
        )

        backend = self.get_backend()
        glob_kwargs: dict = {"backend": backend}
        if self._glob_helper_path is not None:
            glob_kwargs["glob_helper_path"] = self._glob_helper_path
        return [
            Bash(cwd=self.workdir, backend=backend),
            Edit(backend=backend),
            Glob(**glob_kwargs),
            Grep(backend=backend),
            Read(backend=backend),
            WebSearch(backend=backend),
            WebFetch(backend=backend),
            Write(backend=backend),
        ]

    def get_backend(self) -> BackendBase:
        """Return the workspace's active builtin-tool backend."""
        if self._backend is None:
            raise RuntimeError(
                f"{type(self).__name__} has no active backend. "
                "Initialize the workspace before requesting its backend.",
            )
        return self._backend
