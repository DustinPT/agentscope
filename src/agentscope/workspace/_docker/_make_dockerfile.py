# -*- coding: utf-8 -*-
"""Dockerfile generation + build-context preparation for DockerWorkspace.

The image is keyed by content hash of the Dockerfile text plus all files
COPYed into it. If the tag already exists locally the build is skipped;
otherwise the caller builds with the prepared context.

The image now carries only the shared runtime pieces Docker workspaces
still need locally: ``uv``, optional Node.js for ``mcporter``, and the
standalone glob helper script used by the builtin ``Glob`` tool.
"""

import importlib.resources as _res
import hashlib
import tempfile
from pathlib import Path

from .._utils import _read_glob_helper_bytes

# ── shared constants (also imported by _docker_workspace) ──────────

DEFAULT_BASE_IMAGE = "python:3.11-slim"
DEFAULT_GATEWAY_PORT = 5600

CONTAINER_WORKDIR = "/workspace"
CONTAINER_DATA_DIR = f"{CONTAINER_WORKDIR}/data"
CONTAINER_SKILLS_DIR = f"{CONTAINER_WORKDIR}/skills"
CONTAINER_SESSIONS_DIR = f"{CONTAINER_WORKDIR}/sessions"
CONTAINER_MCP_FILE = f"{CONTAINER_WORKDIR}/.mcp"

GATEWAY_HOME = "/root/.agentscope"
GATEWAY_VENV = f"{GATEWAY_HOME}/.venv"

IMAGE_REPO = "agentscope-workspace"

# ── template loading ───────────────────────────────────────────────

_TEMPLATE_PKG = "agentscope.workspace._docker"
_DOCKERFILE_TEMPLATE = "Dockerfile.template"
_DOCKERFILE_NODE_FROM_TEMPLATE = "Dockerfile.node_from.template"
_DOCKERFILE_NODE_COPY_TEMPLATE = "Dockerfile.node_copy.template"


def _read_template(name: str) -> str:
    """Read a packaged template file as text."""
    return _res.files(_TEMPLATE_PKG).joinpath(name).read_text(encoding="utf-8")


def render_dockerfile(
    *,
    base_image: str = DEFAULT_BASE_IMAGE,
    gateway_home: str = GATEWAY_HOME,
    container_workdir: str = CONTAINER_WORKDIR,
    node_version: str | None = None,
) -> str:
    """Render the Dockerfile by substituting into the template files."""
    if node_version:
        nf_raw = _read_template(_DOCKERFILE_NODE_FROM_TEMPLATE).format(
            node_version=node_version,
        )
        nc_raw = _read_template(_DOCKERFILE_NODE_COPY_TEMPLATE)
        node_from_block = nf_raw.rstrip() + "\n"
        node_copy_block = nc_raw.rstrip() + "\n\n"
    else:
        node_from_block = ""
        node_copy_block = ""

    return _read_template(_DOCKERFILE_TEMPLATE).format(
        base_image=base_image,
        gateway_home=gateway_home,
        container_workdir=container_workdir,
        node_from_block=node_from_block,
        node_copy_block=node_copy_block,
    )


def _render_requirements(extra_pip: list[str]) -> str:
    """Render optional runtime extras for the workspace venv."""
    if not extra_pip:
        return ""
    return "\n".join(extra_pip) + "\n"


def compute_image_tag(
    dockerfile_text: str,
    copy_files: dict[str, bytes],
) -> str:
    """Hash the Dockerfile and COPY payloads into a deterministic tag."""
    h = hashlib.sha256()
    h.update(b"DOCKERFILE\x00")
    h.update(dockerfile_text.encode("utf-8"))
    for name in sorted(copy_files):
        h.update(b"\x00FILE\x00")
        h.update(name.encode("utf-8"))
        h.update(b"\x00")
        h.update(copy_files[name])
    return f"{IMAGE_REPO}:{h.hexdigest()[:12]}"


def prepare_build_context(
    *,
    base_image: str = DEFAULT_BASE_IMAGE,
    gateway_home: str = GATEWAY_HOME,
    container_workdir: str = CONTAINER_WORKDIR,
    node_version: str | None = None,
    extra_pip: list[str] | None = None,
) -> tuple[Path, str, dict[str, bytes]]:
    """Assemble a temporary build context directory."""
    dockerfile_text = render_dockerfile(
        base_image=base_image,
        gateway_home=gateway_home,
        container_workdir=container_workdir,
        node_version=node_version,
    )
    requirements_text = _render_requirements(list(extra_pip or []))
    glob_helper_bytes = _read_glob_helper_bytes()

    copy_files: dict[str, bytes] = {
        "requirements.txt": requirements_text.encode("utf-8"),
        "_glob_helper.py": glob_helper_bytes,
    }
    tag = compute_image_tag(dockerfile_text, copy_files)

    ctx_dir = Path(tempfile.mkdtemp(prefix="as-ws-build-"))
    (ctx_dir / "Dockerfile").write_text(dockerfile_text, encoding="utf-8")
    (ctx_dir / "requirements.txt").write_bytes(copy_files["requirements.txt"])
    (ctx_dir / "_glob_helper.py").write_bytes(glob_helper_bytes)
    return ctx_dir, tag, copy_files
