# -*- coding: utf-8 -*-
"""Bootstrap helpers for :class:`E2BWorkspace` first-time provisioning."""

from ..._logging import logger

# ── shared constants ───────────────────────────────────────────────

DEFAULT_TEMPLATE = "base"
DEFAULT_TIMEOUT = 300
DEFAULT_GATEWAY_PORT = 5600

SANDBOX_USER_HOME = "/home/user"

SANDBOX_WORKDIR = f"{SANDBOX_USER_HOME}/workspace"
SANDBOX_DATA_DIR = f"{SANDBOX_WORKDIR}/data"
SANDBOX_AGENTS_DIR = f"{SANDBOX_WORKDIR}/agents"
SANDBOX_MCPS_DIR = f"{SANDBOX_WORKDIR}/mcps"
SANDBOX_SKILLS_DIR = f"{SANDBOX_WORKDIR}/skills"
SANDBOX_SESSIONS_DIR = f"{SANDBOX_WORKDIR}/sessions"
SANDBOX_MCP_FILE = f"{SANDBOX_WORKDIR}/.mcp"

GATEWAY_HOME = f"{SANDBOX_USER_HOME}/.agentscope"
GATEWAY_VENV = f"{GATEWAY_HOME}/.venv"

UV_BIN = f"{SANDBOX_USER_HOME}/.local/bin/uv"
NODE_HOME = f"{SANDBOX_USER_HOME}/.local/node"

METADATA_WORKSPACE_ID_KEY = "agentscope.workspace.id"


def bootstrap_commands() -> list[str]:
    """Return the shell commands to provision a fresh E2B sandbox."""
    return [
        f"mkdir -p {SANDBOX_DATA_DIR} {SANDBOX_AGENTS_DIR} "
        f"{SANDBOX_SESSIONS_DIR} {GATEWAY_HOME} {SANDBOX_USER_HOME}/.local/bin",
        "if ! command -v node >/dev/null 2>&1; then "
        "NODE_DIST=$(curl -fsSL https://nodejs.org/dist/latest-v24.x/SHASUMS256.txt "
        "| awk '/linux-x64.tar.xz$/ {print $2; exit}') && "
        "curl -fsSL \"https://nodejs.org/dist/latest-v24.x/${NODE_DIST}\" "
        f"-o /tmp/node.tar.xz && rm -rf {NODE_HOME} && mkdir -p {NODE_HOME} && "
        f"tar -xJf /tmp/node.tar.xz -C {NODE_HOME} --strip-components=1 && "
        f"ln -sf {NODE_HOME}/bin/node {SANDBOX_USER_HOME}/.local/bin/node && "
        f"ln -sf {NODE_HOME}/bin/npm {SANDBOX_USER_HOME}/.local/bin/npm && "
        f"ln -sf {NODE_HOME}/bin/npx {SANDBOX_USER_HOME}/.local/bin/npx && "
        "rm -f /tmp/node.tar.xz; fi",
        f"curl -LsSf https://astral.sh/uv/install.sh "
        f"| env UV_INSTALL_DIR={SANDBOX_USER_HOME}/.local/bin "
        f"INSTALLER_NO_MODIFY_PATH=1 sh",
    ]


def log_bootstrap_attempt(workspace_id: str) -> None:
    """Single info-level log so first-time bootstraps are easy to spot."""
    logger.info(
        "E2BWorkspace: bootstrapping sandbox for workspace_id=%r",
        workspace_id,
    )
