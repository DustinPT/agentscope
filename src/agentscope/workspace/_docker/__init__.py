# -*- coding: utf-8 -*-
"""Docker-backed workspace.

The container image is built on demand from a content-hashed Dockerfile
(see :mod:`._make_dockerfile`); a tag cache hit skips the build. The
image carries only the shared runtime bits Docker workspaces still need
locally, such as ``uv``, optional Node.js for ``mcporter``, and the
standalone glob helper used by builtin tools.
"""

from ._docker_workspace import DockerWorkspace
from ._docker_backend import DockerBackend

__all__ = ["DockerWorkspace", "DockerBackend"]
