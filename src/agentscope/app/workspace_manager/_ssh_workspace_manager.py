# -*- coding: utf-8 -*-
"""Workspace manager for SSH-backed workspaces."""

from __future__ import annotations

import posixpath

from ...workspace._ssh import SSHWorkspace
from ._base import IsolationPolicy
from ._local_workspace_manager import LocalWorkspaceManager


class SSHWorkspaceManager(LocalWorkspaceManager):
    """Manage SSHWorkspace instances with local-manager semantics."""

    def __init__(
        self,
        basedir: str,
        *,
        ssh_target: str,
        ssh_port: int | None = None,
        ssh_config_path: str | None = None,
        ssh_options: list[str] | None = None,
        isolation: IsolationPolicy = IsolationPolicy.PER_AGENT,
        default_mcps: list | None = None,
        skill_paths: list[str] | None = None,
        ttl: float = 3600.0,
    ) -> None:
        super().__init__(
            basedir=basedir,
            isolation=isolation,
            default_mcps=default_mcps,
            skill_paths=skill_paths,
            ttl=ttl,
        )
        self._basedir = posixpath.normpath(basedir)
        self._ssh_target = ssh_target
        self._ssh_port = ssh_port
        self._ssh_config_path = ssh_config_path
        self._ssh_options = list(ssh_options or [])

    async def _build_workspace(
        self,
        workspace_id: str,
        user_id: str,
        agent_id: str,
    ) -> SSHWorkspace:
        del user_id, agent_id
        workdir = posixpath.join(self._basedir, workspace_id)
        return SSHWorkspace(
            workspace_id=workspace_id,
            workdir=workdir,
            ssh_target=self._ssh_target,
            ssh_port=self._ssh_port,
            ssh_config_path=self._ssh_config_path,
            ssh_options=self._ssh_options,
        )
