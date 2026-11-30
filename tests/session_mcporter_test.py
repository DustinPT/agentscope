# -*- coding: utf-8 -*-
"""Tests for SessionMcporter runtime command wiring."""

import json
import os
import tempfile
from types import SimpleNamespace
from unittest.async_case import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from agentscope.app.storage import AgentMCPAsset
from agentscope.mcp import MCPClient
from agentscope.app._service._session_mcporter import SessionMcporter
from agentscope.tool import LocalBackend


class SessionMcporterTest(IsolatedAsyncioTestCase):
    """Verify SessionMcporter runs mcporter with the workspace root."""

    async def test_run_passes_workspace_root_to_mcporter(self) -> None:
        """Each mcporter invocation should use the session config and workspace cwd."""
        backend = Mock()
        backend.exec_shell = AsyncMock(
            return_value=Mock(exit_code=0, stdout=b"{}", stderr=b""),
        )
        backend.join_path.return_value = (
            "/workspace/.runtime/sessions/session-1/config/mcporter.json"
        )
        workspace = Mock()
        workspace.workdir = "/workspace"
        workspace.get_backend.return_value = backend

        mcporter = SessionMcporter(
            workspace=workspace,
            session_id="session-1",
            catalog=Mock(),
        )

        await mcporter._run("list", "playwright", "--json")

        backend.exec_shell.assert_awaited_once()
        command = backend.exec_shell.await_args.args[0]
        self.assertEqual(
            command,
            [
                "mcporter",
                "--config",
                "/workspace/.runtime/sessions/session-1/config/mcporter.json",
                "list",
                "playwright",
                "--json",
            ],
        )
        self.assertEqual(
            backend.exec_shell.await_args.kwargs["cwd"],
            "/workspace",
        )

    async def test_use_mcp_writes_persisted_stdio_config(self) -> None:
        """Stdio MCP entries should persist runtime cwd and resolved args."""
        with tempfile.TemporaryDirectory() as workdir:
            backend = LocalBackend()
            mcp_dir = backend.join_path(
                workdir,
                ".runtime",
                "cache",
                "mcps",
                "playwright-hash-1",
            )
            await backend.ensure_dir(mcp_dir)
            await backend.write_file(
                backend.join_path(mcp_dir, "server.py"),
                b"print('hello')\n",
            )
            workspace = Mock()
            workspace.workdir = workdir
            workspace.get_backend.return_value = backend

            mcporter = SessionMcporter(
                workspace=workspace,
                session_id="session-1",
                catalog=Mock(),
            )
            mcporter._resolve_entry_client = AsyncMock(  # type: ignore[method-assign]
                return_value=SimpleNamespace(
                    name="playwright",
                    description="",
                    mcp_config=SimpleNamespace(
                        type="stdio_mcp",
                        command="uv",
                        args=["run", "python", "server.py"],
                        env={},
                        cwd=mcp_dir,
                    ),
                ),
            )
            mcporter.list_server = AsyncMock(return_value={"tools": []})  # type: ignore[method-assign]

            await mcporter.use_mcp("playwright")

            payload = json.loads(
                (await backend.read_file(mcporter.config_path)).decode("utf-8"),
            )
            server = payload["mcpServers"]["playwright"]
            self.assertEqual(
                server["cwd"],
                workdir,
            )
            self.assertEqual(
                server["args"],
                [
                    "run",
                    "python",
                    backend.join_path(mcp_dir, "server.py"),
                ],
            )
            self.assertEqual(
                server["env"]["AGENTSCOPE_SESSION_ID"],
                "session-1",
            )

    async def test_use_mcp_installs_asset_into_session_dir(self) -> None:
        """Asset-backed MCPs should install into the session-local workspace path."""
        with tempfile.TemporaryDirectory() as workdir, tempfile.TemporaryDirectory() as asset_dir:
            backend = LocalBackend()
            source_dir = os.path.join(asset_dir, "playwright")
            os.makedirs(source_dir, exist_ok=True)
            source_server = os.path.join(source_dir, "server.py")
            with open(source_server, "w", encoding="utf-8") as file_obj:
                file_obj.write("print('hello')\n")

            workspace = Mock()
            workspace.workdir = workdir
            workspace.get_backend.return_value = backend

            asset_client = MCPClient.model_validate(
                {
                    "name": "playwright",
                    "description": "Playwright MCP",
                    "is_stateful": True,
                    "mcp_config": {
                        "type": "stdio_mcp",
                        "command": "uv",
                        "args": ["run", "python", "{{MCP_DIR}}/server.py"],
                    },
                },
            )
            entry = Mock()
            entry.client = None
            entry.asset = AgentMCPAsset(
                name="playwright",
                archive_name="playwright.zip",
                dir=source_dir,
                content_hash="hash-1",
                client=asset_client,
            )

            catalog = Mock()
            catalog.get_entry.return_value = entry
            mcporter = SessionMcporter(
                workspace=workspace,
                session_id="session-1",
                catalog=catalog,
            )
            mcporter.list_server = AsyncMock(return_value={"tools": []})  # type: ignore[method-assign]

            await mcporter.use_mcp("playwright")

            installed_dir = backend.join_path(
                workdir,
                ".runtime",
                "cache",
                "mcps",
                "playwright-hash-1",
            )
            self.assertTrue(await backend.is_dir(installed_dir))
            self.assertEqual(
                (await backend.read_file(backend.join_path(installed_dir, "server.py"))).decode("utf-8"),
                "print('hello')\n",
            )
            payload = json.loads(
                (await backend.read_file(mcporter.config_path)).decode("utf-8"),
            )
            self.assertEqual(
                payload["mcpServers"]["playwright"]["args"],
                ["run", "python", backend.join_path(installed_dir, "server.py")],
            )
