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
