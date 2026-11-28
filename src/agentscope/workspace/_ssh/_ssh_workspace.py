# -*- coding: utf-8 -*-
"""SSH-backed workspace."""

from __future__ import annotations

import shutil

from ...tool import SSHBackend
from .._local_workspace import LocalWorkspace
from .._utils import DEFAULT_WORKSPACE_INSTRUCTIONS


class SSHWorkspace(LocalWorkspace):
    """Workspace whose builtin tools run on a remote host over SSH."""

    def __init__(
        self,
        *,
        workdir: str,
        ssh_target: str,
        ssh_port: int | None = None,
        ssh_config_path: str | None = None,
        ssh_options: list[str] | None = None,
        workspace_id: str | None = None,
        instructions: str = DEFAULT_WORKSPACE_INSTRUCTIONS,
    ) -> None:
        super().__init__(
            workdir=workdir,
            workspace_id=workspace_id,
            instructions=instructions,
        )
        self.instructions = instructions.format(
            backend="ssh",
            workdir=self.workdir,
        )
        self._ssh_target = ssh_target
        self._ssh_port = ssh_port
        self._ssh_config_path = ssh_config_path
        self._ssh_options = list(ssh_options or [])
        self._backend = None

    async def initialize(self) -> None:
        """Initialize the SSH-backed builtin-tool backend."""
        if self.is_alive:
            return

        if shutil.which("ssh") is None:
            raise FileNotFoundError("SSH executable 'ssh' not found in PATH.")
        if shutil.which("scp") is None:
            raise FileNotFoundError("SCP executable 'scp' not found in PATH.")

        backend = SSHBackend(
            ssh_target=self._ssh_target,
            remote_root=self.workdir,
            ssh_port=self._ssh_port,
            ssh_config_path=self._ssh_config_path,
            ssh_options=self._ssh_options,
        )
        await backend.ensure_dir(self.workdir)
        await backend.ensure_dir(backend.join_path(self.workdir, "sessions"))
        await backend.ensure_dir(backend.join_path(self.workdir, "projects"))
        self._backend = backend
        self.is_alive = True

    async def reset(self) -> None:
        """Delete persisted workspace state on the remote host."""
        backend = self.get_backend()
        for subdir in ("sessions", "projects"):
            await backend.delete_path(backend.join_path(self.workdir, subdir))

    async def close(self) -> None:
        """Release backend resources."""
        self._backend = None
        self.is_alive = False
