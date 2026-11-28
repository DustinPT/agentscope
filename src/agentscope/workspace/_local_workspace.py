# -*- coding: utf-8 -*-
"""The local workspace class."""
import os
import shutil

import aiofiles

from ._base import WorkspaceBase
from ._utils import DEFAULT_WORKSPACE_INSTRUCTIONS
from ..tool import (
    ToolBase,
    Edit,
    Glob,
    Grep,
    Read,
    WebFetch,
    WebSearch,
    Write,
)
from ..tool._builtin._backend import LocalBackend
from ..tool._builtin._powershell import PowerShell



class LocalWorkspace(WorkspaceBase):
    # pylint: disable=line-too-long
    """Local-directory workspace.

    Layout::

        {workdir}/
        └── sessions/     # per-session runtime files
    """  # noqa: E501

    def __init__(
        self,
        *,
        workdir: str,
        workspace_id: str | None = None,
        instructions: str = DEFAULT_WORKSPACE_INSTRUCTIONS,
    ) -> None:
        """Construct a :class:`LocalWorkspace`.

        Args:
            workdir (`str`):
                Filesystem path to the workspace root. Created on
                demand. Always resolved to an absolute path.
            workspace_id (`str | None`, optional):
                Existing workspace identifier to adopt. ``None``
                generates a fresh UUID.
            instructions (`str`, defaults to \
            `_DEFAULT_WORKSPACE_INSTRUCTIONS`):
                System-prompt fragment template returned by
                :meth:`get_instructions`. Supports the ``{workdir}``
                placeholder.
        """
        super().__init__(workspace_id=workspace_id)

        # ── serializable config ─────────────────────────────────
        self.workdir = os.path.abspath(workdir)
        self.instructions = instructions.format(
            backend="local",
            workdir=self.workdir,
        )

        # ── runtime state ───────────────────────────────────────
        self._backend = LocalBackend()
    async def initialize(self) -> None:
        """Initialise the workspace.

        Prepares only the shared filesystem root.
        """
        if self.is_alive:
            return

        os.makedirs(self.workdir, exist_ok=True)
        for subdir in ("sessions", "projects"):
            os.makedirs(os.path.join(self.workdir, subdir), exist_ok=True)

        self.is_alive = True

    async def get_instructions(self) -> str:
        """Get the workspace instructions."""
        return self.instructions

    async def close(self) -> None:
        """Close the workspace."""
        self.is_alive = False

    async def reset(self) -> None:
        """Return the workspace to an empty state.

        Deletes ``sessions/`` and ``projects/``.
        """
        for sub in ("sessions", "projects"):
            path = os.path.join(self.workdir, sub)
            if await aiofiles.ospath.isdir(path):
                shutil.rmtree(path)

    async def list_tools(self) -> list[ToolBase]:
        """Return builtin tools, using PowerShell as the shell on Windows."""
        if os.name != "nt":
            return await super().list_tools()

        backend = self.get_backend()
        glob_kwargs: dict = {"backend": backend}
        if self._glob_helper_path is not None:
            glob_kwargs["glob_helper_path"] = self._glob_helper_path
        return [
            PowerShell(cwd=self.workdir, backend=backend),
            Edit(backend=backend),
            Glob(**glob_kwargs),
            Grep(backend=backend),
            Read(backend=backend),
            WebSearch(backend=backend),
            WebFetch(backend=backend),
            Write(backend=backend),
        ]
