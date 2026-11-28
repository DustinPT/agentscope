# -*- coding: utf-8 -*-
# pylint: disable=protected-access
"""Test cases for DockerWorkspace."""
import os
import shutil
import subprocess
import tempfile
import unittest
import uuid
from unittest.async_case import IsolatedAsyncioTestCase

from agentscope.workspace import DockerWorkspace


# ── docker daemon detection ────────────────────────────────────────


def _docker_available() -> bool:
    """Return ``True`` iff the Docker daemon is reachable.

    Probes via the ``docker`` CLI rather than the aiodocker async client
    so the check is cheap and synchronous (runs at module import time).
    """
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(
            ["docker", "info"],
            capture_output=True,
            timeout=5,
            check=False,
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return False


_DOCKER_OK = _docker_available()
_SKIP_REASON = "Docker daemon not available"


class TestDockerWorkspacePublicSurface(IsolatedAsyncioTestCase):
    """DockerWorkspace should not expose legacy workspace management."""

    async def test_workspace_has_no_legacy_methods(self) -> None:
        workspace = DockerWorkspace(
            workspace_id=f"test-{uuid.uuid4().hex[:8]}",
            workdir=tempfile.mkdtemp(),
        )
        self.assertFalse(hasattr(workspace, "offload_context"))
        self.assertFalse(hasattr(workspace, "offload_tool_result"))
        self.assertFalse(hasattr(workspace, "list_skills"))
        self.assertFalse(hasattr(workspace, "add_skill"))
        self.assertFalse(hasattr(workspace, "remove_skill"))
        self.assertFalse(hasattr(workspace, "_list_agent_mcps"))
        self.assertFalse(hasattr(workspace, "_add_agent_mcp"))
        self.assertFalse(hasattr(workspace, "_remove_agent_mcp"))
        self.assertFalse(hasattr(workspace, "_reconnect_agent_mcp"))
        self.assertFalse(hasattr(workspace, "sync_mcp_asset"))
        self.assertFalse(hasattr(workspace, "remove_mcp_asset"))
        self.assertFalse(hasattr(workspace, "list_mcp_asset_names"))


# ── lifecycle tests ───────────────────────────────────────────────


@unittest.skipUnless(_DOCKER_OK, _SKIP_REASON)
class TestDockerWorkspaceLifecycle(IsolatedAsyncioTestCase):
    """Test cases for DockerWorkspace lifecycle (init / close / restart)."""

    async def asyncSetUp(self) -> None:
        """Per-test temp workdir; workspace built lazily inside each test."""
        # pylint: disable=consider-using-with
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace_id = f"test-{uuid.uuid4().hex[:8]}"

    async def asyncTearDown(self) -> None:
        """Best-effort cleanup of the temp workdir."""
        self.temp_dir.cleanup()

    async def test_initialize_idempotent(self) -> None:
        """Calling ``initialize`` on a live workspace is a no-op."""
        ws = DockerWorkspace(
            workspace_id=self.workspace_id,
            workdir=self.temp_dir.name,
        )
        try:
            await ws.initialize()
            self.assertTrue(ws.is_alive)
            container = ws._container

            await ws.initialize()  # second call — must be a no-op
            self.assertTrue(ws.is_alive)
            self.assertIs(ws._container, container)
        finally:
            await ws.close()

    async def test_close_marks_inactive(self) -> None:
        """``close`` flips ``is_alive`` and tears the container down."""
        ws = DockerWorkspace(
            workspace_id=self.workspace_id,
            workdir=self.temp_dir.name,
        )
        await ws.initialize()
        self.assertTrue(ws.is_alive)
        await ws.close()
        self.assertFalse(ws.is_alive)
        self.assertIsNone(ws._container)
        self.assertIsNone(ws._client)

    async def test_workspace_mcp_methods_removed(self) -> None:
        """DockerWorkspace no longer exposes direct MCP management methods."""
        ws = DockerWorkspace(
            workspace_id=self.workspace_id,
            workdir=self.temp_dir.name,
        )
        try:
            await ws.initialize()
            self.assertFalse(hasattr(ws, "list_mcps"))
            self.assertFalse(hasattr(ws, "add_mcp"))
            self.assertFalse(hasattr(ws, "remove_mcp"))
            self.assertFalse(hasattr(ws, "reconnect_mcp"))
        finally:
            await ws.close()

    async def test_list_tools_empty(self) -> None:
        """``list_tools`` is always empty — every tool is an MCP tool."""
        ws = DockerWorkspace(
            workspace_id=self.workspace_id,
            workdir=self.temp_dir.name,
        )
        try:
            await ws.initialize()
            self.assertListEqual(await ws.list_tools(), [])
        finally:
            await ws.close()

if __name__ == "__main__":
    unittest.main()
