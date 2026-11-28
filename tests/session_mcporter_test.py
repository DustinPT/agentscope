# -*- coding: utf-8 -*-
"""Tests for SessionMcporter runtime command wiring."""

import json
import tempfile
from types import SimpleNamespace
from unittest.async_case import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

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
            "/workspace/sessions/session-1/config/mcporter.json"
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
                "/workspace/sessions/session-1/config/mcporter.json",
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
            mcp_dir = backend.join_path(workdir, "mcps", "playwright")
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
