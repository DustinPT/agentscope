# -*- coding: utf-8 -*-
"""Test cases for SSHWorkspace."""

import unittest
from unittest.async_case import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from agentscope.app._router._workspace import _build_project_zip
from agentscope.app.workspace_manager import SSHWorkspaceManager
from agentscope.workspace import SSHBackend
from agentscope.workspace._ssh import SSHWorkspace


class TestSSHWorkspacePublicSurface(IsolatedAsyncioTestCase):
    """SSHWorkspace should not expose legacy workspace management."""

    async def test_workspace_has_no_legacy_methods(self) -> None:
        workspace = SSHWorkspace(
            workdir="/remote/workspace",
            ssh_target="builder",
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


class TestSSHWorkspaceLifecycle(IsolatedAsyncioTestCase):
    """Test cases for SSHWorkspace lifecycle."""

    async def test_initialize_and_close(self) -> None:
        with (
            patch.object(SSHBackend, "initialize", new=AsyncMock()) as initialize,
            patch.object(SSHBackend, "ensure_dir", new=AsyncMock()) as ensure_dir,
            patch(
                "agentscope.workspace._ssh._ssh_workspace.write_file_atomic",
                new=AsyncMock(),
            ) as write_file_atomic,
        ):
            workspace = SSHWorkspace(
                workspace_id="test-ssh-workspace",
                workdir="/remote/workspace",
                ssh_target="builder",
            )
            await workspace.initialize()

            self.assertTrue(workspace.is_alive)
            self.assertIsInstance(workspace.get_backend(), SSHBackend)
            initialize.assert_awaited_once()
            self.assertGreaterEqual(ensure_dir.await_count, 3)
            write_file_atomic.assert_awaited_once()

            await workspace.close()
            self.assertFalse(workspace.is_alive)


class TestSSHWorkspaceManager(IsolatedAsyncioTestCase):
    """SSHWorkspaceManager should reuse cached workspaces."""

    async def test_get_workspace_reuses_cache(self) -> None:
        manager = SSHWorkspaceManager(
            basedir="/remote/base",
            ssh_target="builder",
        )
        with patch.object(SSHWorkspace, "initialize", new=AsyncMock(return_value=None)):
            first = await manager.get_workspace("user", "agent", "session", "wid-1")
            second = await manager.get_workspace("user", "agent", "session", "wid-1")
            await manager.wait_until_ready("wid-1", timeout=1.0)

        self.assertEqual(first.workspace_id, "wid-1")
        self.assertEqual(second.workspace_id, "wid-1")
        self.assertIs(first.runtime, second.runtime)
        self.assertEqual(len(manager._cache), 1)


class _FakeWorkspace:
    def __init__(self, backend: SSHBackend) -> None:
        self._backend = backend

    def get_backend(self) -> SSHBackend:
        return self._backend


class TestWorkspaceZipRouting(IsolatedAsyncioTestCase):
    """Workspace zip helper should treat SSH backend as remote."""

    async def test_build_project_zip_supports_ssh_backend(self) -> None:
        workspace = _FakeWorkspace(
            SSHBackend(
                ssh_target="builder",
                remote_root="/remote/base",
            ),
        )
        with (
            patch(
                "agentscope.app._router._workspace._build_remote_zip",
                new=AsyncMock(return_value="/tmp/ssh-workspace.zip"),
            ) as build_remote_zip,
            patch(
                "agentscope.app._router._workspace._cleanup_remote_temp_zip",
                new=AsyncMock(),
            ) as cleanup_remote_temp_zip,
        ):
            zip_path, cleanup = await _build_project_zip(
                workspace,
                "/remote/base/project",
                "project",
                allow_missing=False,
            )

            self.assertEqual(zip_path, "/tmp/ssh-workspace.zip")
            build_remote_zip.assert_awaited_once_with(
                workspace,
                "/remote/base/project",
                "project",
                allow_missing=False,
            )

            await cleanup()
            cleanup_remote_temp_zip.assert_awaited_once_with(
                workspace,
                "/tmp/ssh-workspace.zip",
            )


if __name__ == "__main__":
    unittest.main()
