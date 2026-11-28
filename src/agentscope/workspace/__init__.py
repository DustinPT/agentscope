# -*- coding: utf-8 -*-
"""The workspace module in agentscope."""


from ._base import WorkspaceBase
from ._context import AgentWorkspaceContext
from ._local_workspace import LocalWorkspace
from ._docker import DockerBackend, DockerWorkspace
from ._e2b import E2BBackend, E2BWorkspace
from ._ssh import SSHBackend, SSHWorkspace
from ._srt import SRTBackend, SRTWorkspace


__all__ = [
    "WorkspaceBase",
    "AgentWorkspaceContext",
    "LocalWorkspace",
    "DockerBackend",
    "DockerWorkspace",
    "E2BBackend",
    "E2BWorkspace",
    "SSHBackend",
    "SSHWorkspace",
    "SRTBackend",
    "SRTWorkspace",
]
