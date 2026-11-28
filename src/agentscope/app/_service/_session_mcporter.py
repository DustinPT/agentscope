# -*- coding: utf-8 -*-
"""Session-scoped mcporter integration running inside the workspace."""

from __future__ import annotations

import json
from dataclasses import dataclass

from ...mcp import MCPClient
from ...workspace import AgentWorkspaceContext
from ._fixed_mcp_catalog import FixedMCPCatalog, FixedMCPEntry

_SESSION_ENV_KEY = "AGENTSCOPE_SESSION_ID"


@dataclass(frozen=True, slots=True)
class MCPToolSummary:
    """One lightweight MCP tool description."""

    name: str
    description: str


@dataclass(frozen=True, slots=True)
class McporterCommandError(RuntimeError):
    """Structured mcporter command failure."""

    action: str
    exit_code: int
    stdout: str
    stderr: str

    def __str__(self) -> str:
        detail = self.stderr.strip() or self.stdout.strip()
        if detail:
            return detail
        return f"mcporter {self.action} failed with exit code {self.exit_code}."


class SessionMcporter:
    """Manage session-local mcporter config inside one workspace."""

    def __init__(
        self,
        *,
        workspace: AgentWorkspaceContext,
        session_id: str,
        catalog: FixedMCPCatalog,
    ) -> None:
        self._workspace = workspace
        self._session_id = session_id
        self._catalog = catalog

    @property
    def config_path(self) -> str:
        """Return the session-local mcporter config path."""
        backend = self._workspace.get_backend()
        return backend.join_path(
            self._workspace.workdir,
            "sessions",
            self._session_id,
            "config",
            "mcporter.json",
        )

    @property
    def assets_root(self) -> str:
        """Return the session-local directory for installed MCP packages."""
        backend = self._workspace.get_backend()
        return backend.join_path(
            self._workspace.workdir,
            "sessions",
            self._session_id,
            "mcps",
        )

    def _asset_dir(self, name: str) -> str:
        """Return one session-installed MCP package directory."""
        backend = self._workspace.get_backend()
        return backend.join_path(self.assets_root, name)

    def _asset_hash_path(self, name: str) -> str:
        """Return the content-hash marker path for one installed package."""
        backend = self._workspace.get_backend()
        return backend.join_path(self._asset_dir(name), ".agentscope_asset_hash")

    async def _run(
        self,
        *args: str,
    ) -> tuple[int, str, str]:
        backend = self._workspace.get_backend()
        result = await backend.exec_shell(
            ["mcporter", "--config", self.config_path, *args],
            cwd=self._workspace.workdir,
        )
        stdout = result.stdout.decode("utf-8", errors="replace")
        stderr = result.stderr.decode("utf-8", errors="replace")
        if self._should_retry_with_npx(result.exit_code, stdout, stderr):
            npx_command = await self._resolve_npx_command()
            result = await backend.exec_shell(
                [*npx_command, "--config", self.config_path, *args],
                cwd=self._workspace.workdir,
            )
        return (
            result.exit_code,
            result.stdout.decode("utf-8", errors="replace"),
            result.stderr.decode("utf-8", errors="replace"),
        )

    @staticmethod
    def _should_retry_with_npx(
        exit_code: int,
        stdout: str,
        stderr: str,
    ) -> bool:
        """Return whether the workspace likely lacks a direct mcporter binary."""
        if exit_code not in {-1, 127}:
            return False
        combined = f"{stdout}\n{stderr}".lower()
        return any(
            marker in combined
            for marker in (
                "mcporter: not found",
                "command not found",
                "no such file or directory",
                "executable file not found",
            )
        )

    async def _resolve_npx_command(self) -> list[str]:
        """Resolve a usable npx-based mcporter command prefix."""
        backend = self._workspace.get_backend()
        expanded = await backend.expanduser("~/.local/bin/npx")
        if await backend.file_exists(expanded):
            return [expanded, "--yes", "mcporter"]
        return ["npx", "--yes", "mcporter"]

    @staticmethod
    def _raise_command_error(
        *,
        action: str,
        exit_code: int,
        stdout: str,
        stderr: str,
    ) -> None:
        raise McporterCommandError(
            action=action,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
        )

    @staticmethod
    def _replace_vars(value: str, mapping: dict[str, str]) -> str:
        text = value
        for key, replacement in mapping.items():
            text = text.replace(f"{{{{{key}}}}}", replacement)
        return text

    async def _read_config_payload(self) -> dict:
        """Load the session mcporter config, creating a default structure if missing."""
        backend = self._workspace.get_backend()
        try:
            raw = await backend.read_file(self.config_path)
        except Exception:
            return {"mcpServers": {}}
        payload = json.loads(raw.decode("utf-8"))
        servers = payload.get("mcpServers")
        if servers is None:
            payload["mcpServers"] = {}
            return payload
        if not isinstance(servers, dict):
            raise ValueError("Invalid mcporter config: missing mcpServers object.")
        return payload

    async def _write_config_payload(self, payload: dict) -> None:
        """Persist one full session mcporter config payload."""
        backend = self._workspace.get_backend()
        await backend.ensure_dir(backend.dirname(self.config_path))
        await backend.write_file(
            self.config_path,
            json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
        )

    async def _install_asset(
        self,
        entry: FixedMCPEntry,
    ) -> str:
        """Install one asset-backed MCP package into the session workspace."""
        if entry.asset is None:
            raise KeyError(entry.name)

        backend = self._workspace.get_backend()
        target_dir = self._asset_dir(entry.asset.name)
        marker_path = self._asset_hash_path(entry.asset.name)
        if await backend.is_dir(target_dir) and await backend.file_exists(marker_path):
            try:
                current_hash = (
                    await backend.read_file(marker_path)
                ).decode("utf-8", errors="replace").strip()
            except Exception:
                current_hash = ""
            if current_hash == entry.asset.content_hash:
                return target_dir

        if await backend.file_exists(target_dir):
            await backend.delete_path(target_dir)
        await backend.ensure_dir(self.assets_root)
        await backend.upload_directory(entry.asset.dir, target_dir)
        await backend.write_file(
            marker_path,
            entry.asset.content_hash.encode("utf-8"),
        )
        return target_dir

    async def _resolve_entry_client(
        self,
        entry: FixedMCPEntry,
    ) -> MCPClient:
        if entry.client is not None:
            return entry.client
        if entry.asset is None:
            raise KeyError(entry.name)

        mcp_dir = await self._install_asset(entry)
        mapping = {
            "WORKSPACE_DIR": self._workspace.workdir,
            "MCP_DIR": mcp_dir,
        }
        payload = entry.asset.client.model_dump(mode="json")
        config = payload["mcp_config"]
        if config["type"] == "stdio_mcp":
            config["command"] = self._replace_vars(config["command"], mapping)
            config["args"] = [
                self._replace_vars(arg, mapping)
                for arg in (config.get("args") or [])
            ] or None
            config["env"] = {
                key: self._replace_vars(value, mapping)
                for key, value in (config.get("env") or {}).items()
            } or None
            if config.get("cwd") is not None:
                config["cwd"] = self._replace_vars(str(config["cwd"]), mapping)
        return MCPClient.model_validate(payload)

    async def resolve_client(
        self,
        name: str,
    ) -> MCPClient:
        """Resolve one catalog entry to the normalized MCP client config."""
        entry = self._catalog.get_entry(name)
        if entry is None:
            raise KeyError(name)
        return await self._resolve_entry_client(entry)

    async def _resolve_stdio_token(
        self,
        value: str,
        *,
        base_dir: str,
    ) -> str:
        """Resolve one stdio command/arg token to an absolute path when appropriate."""
        if not value or value.startswith("-"):
            return value
        backend = self._workspace.get_backend()
        expanded = await backend.expanduser(value)
        absolute = backend.abspath(expanded, cwd=base_dir)
        if absolute == expanded:
            return expanded
        if await backend.file_exists(absolute) or await backend.is_dir(absolute):
            return absolute
        return expanded

    async def _build_server_payload(
        self,
        client: MCPClient,
    ) -> dict[str, object]:
        """Convert one MCP client definition into one mcporter config entry."""
        if client.mcp_config.type == "stdio_mcp":
            runtime_cwd = self._workspace.workdir
            resolve_base_dir = str(client.mcp_config.cwd or runtime_cwd)
            merged_env = dict(client.mcp_config.env or {})
            merged_env[_SESSION_ENV_KEY] = self._session_id
            payload: dict[str, object] = {
                "command": await self._resolve_stdio_token(
                    client.mcp_config.command,
                    base_dir=resolve_base_dir,
                ),
                "args": [
                    await self._resolve_stdio_token(arg, base_dir=resolve_base_dir)
                    for arg in (client.mcp_config.args or [])
                ],
                "env": merged_env,
                "cwd": runtime_cwd,
            }
            if client.description:
                payload["description"] = client.description
            return payload

        payload = {
            "url": client.mcp_config.url,
        }
        if client.mcp_config.headers:
            payload["headers"] = dict(client.mcp_config.headers)
        if client.description:
            payload["description"] = client.description
        return payload

    async def _persist_client(
        self,
        client: MCPClient,
    ) -> None:
        """Upsert one MCP client definition into the session config."""
        payload = await self._read_config_payload()
        servers = payload["mcpServers"]
        if not isinstance(servers, dict):
            raise ValueError("Invalid mcporter config: missing mcpServers object.")
        servers[client.name] = await self._build_server_payload(client)
        await self._write_config_payload(payload)

    async def use_mcp(
        self,
        name: str,
    ) -> list[MCPToolSummary]:
        """Ensure one fixed MCP is configured in the session config."""
        entry = self._catalog.get_entry(name)
        if entry is None:
            raise KeyError(name)

        backend = self._workspace.get_backend()
        await backend.ensure_dir(backend.dirname(self.config_path))
        client = await self._resolve_entry_client(entry)
        await self._persist_client(client)

        payload = await self.list_server(name)
        tools = payload.get("tools")
        if not isinstance(tools, list):
            return []
        summaries: list[MCPToolSummary] = []
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            tool_name = tool.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                continue
            description = tool.get("description")
            summaries.append(
                MCPToolSummary(
                    name=tool_name,
                    description=description if isinstance(description, str) else "",
                ),
            )
        return summaries

    async def list_server(
        self,
        name: str,
        *,
        schema: bool = False,
    ) -> dict:
        """Return one mcporter list payload."""
        args = ["list", name, "--json"]
        if schema:
            args.insert(2, "--schema")
        exit_code, stdout, stderr = await self._run(*args)
        if exit_code != 0:
            self._raise_command_error(
                action=f"list {name}",
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
            )
        return json.loads(stdout)

    async def read_tool_schema(
        self,
        name: str,
        tool_name: str,
    ) -> dict:
        """Return one MCP tool schema."""
        payload = await self.list_server(name, schema=True)
        tools = payload.get("tools")
        if not isinstance(tools, list):
            raise KeyError(tool_name)
        for tool in tools:
            if isinstance(tool, dict) and tool.get("name") == tool_name:
                return tool
        raise KeyError(tool_name)

    async def call_tool(
        self,
        name: str,
        tool_name: str,
        arguments: dict,
    ) -> tuple[str, dict | None]:
        """Call one MCP tool through mcporter."""
        exit_code, stdout, stderr = await self._run(
            "call",
            f"{name}.{tool_name}",
            "--args",
            json.dumps(arguments, ensure_ascii=False),
            "--output",
            "json",
        )
        if exit_code != 0:
            self._raise_command_error(
                action=f"call {name}.{tool_name}",
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
            )
        text = stdout.strip()
        try:
            return text, json.loads(text)
        except json.JSONDecodeError:
            return text, None
