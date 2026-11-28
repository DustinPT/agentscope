# -*- coding: utf-8 -*-
"""Test cases for E2BWorkspace.

The whole module is skipped when the ``E2B_API_KEY`` environment variable is
not set, because every test requires a live E2B cloud sandbox.
"""
import os
import unittest
from unittest.async_case import IsolatedAsyncioTestCase

from agentscope.workspace import E2BWorkspace


# ── E2B availability check ─────────────────────────────────────────

_E2B_API_KEY = os.getenv("E2B_API_KEY", "")
_SKIP_REASON = "E2B_API_KEY environment variable is not set"


# ── lifecycle tests ────────────────────────────────────────────────


class TestE2BWorkspacePublicSurface(IsolatedAsyncioTestCase):
    """E2BWorkspace should not expose offload methods directly."""

    async def test_workspace_has_no_legacy_methods(self) -> None:
        workspace = E2BWorkspace(api_key="test-key")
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


@unittest.skipUnless(_E2B_API_KEY, _SKIP_REASON)
class TestE2BWorkspaceLifecycle(IsolatedAsyncioTestCase):
    """Test cases for E2BWorkspace lifecycle.

    Each test creates a real E2B cloud sandbox and tears it down
    (``pause``) afterwards.  The suite is skipped entirely when
    ``E2B_API_KEY`` is absent so that CI runs without E2B credentials
    are unaffected.
    """

    async def asyncSetUp(self) -> None:
        """No shared setup — each test manages its own workspace."""

    async def asyncTearDown(self) -> None:
        """No shared teardown — each test closes its own workspace."""

    async def test_initialize_without_workspace_mcp_methods(self) -> None:
        """``initialize`` succeeds and direct MCP management methods are absent."""
        workspace = E2BWorkspace(
            api_key=_E2B_API_KEY,
        )

        await workspace.initialize()
        self.assertFalse(hasattr(workspace, "list_mcps"))
        self.assertFalse(hasattr(workspace, "add_mcp"))
        self.assertFalse(hasattr(workspace, "remove_mcp"))
        self.assertFalse(hasattr(workspace, "reconnect_mcp"))

        await workspace.close()
