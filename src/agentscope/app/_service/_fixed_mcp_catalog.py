# -*- coding: utf-8 -*-
"""Catalog of fixed MCP servers disclosed independently of workspace state."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from ...mcp import MCPClient
from ..storage import AgentMCPAsset


@dataclass(frozen=True, slots=True)
class FixedMCPEntry:
    """One fixed MCP server definition."""

    name: str
    description: str
    client: MCPClient | None = None
    asset: AgentMCPAsset | None = None
    source: str = "agent"


class FixedMCPCatalog:
    """Stable catalog of fixed MCP servers for one agent runtime."""

    def __init__(self, entries: list[FixedMCPEntry]) -> None:
        deduped: dict[str, FixedMCPEntry] = {}
        for entry in entries:
            deduped[entry.name] = entry
        self._entries = {
            entry.name: entry
            for entry in sorted(
                deduped.values(),
                key=lambda item: item.name.lower(),
            )
        }

    @classmethod
    def from_sources(
        cls,
        *,
        default_mcps: list[MCPClient] | None = None,
        agent_mcps: list[MCPClient] | None = None,
        agent_mcp_assets: list[AgentMCPAsset] | None = None,
    ) -> "FixedMCPCatalog":
        """Build one catalog from manager defaults and agent config."""
        entries: list[FixedMCPEntry] = []
        for client in default_mcps or []:
            entries.append(
                FixedMCPEntry(
                    name=client.name,
                    description=(client.description or "").strip(),
                    client=client,
                    source="manager",
                ),
            )
        for client in agent_mcps or []:
            entries.append(
                FixedMCPEntry(
                    name=client.name,
                    description=(client.description or "").strip(),
                    client=client,
                    source="agent",
                ),
            )
        for asset in agent_mcp_assets or []:
            entries.append(
                FixedMCPEntry(
                    name=asset.name,
                    description=(asset.client.description or "").strip(),
                    asset=asset,
                    source="asset",
                ),
            )
        return cls(entries)

    def list_entries(self) -> list[FixedMCPEntry]:
        """Return entries in stable order."""
        return list(self._entries.values())

    def get_entry(self, name: str) -> FixedMCPEntry | None:
        """Return one fixed MCP entry by exact name."""
        return self._entries.get(name)

    @property
    def fingerprint(self) -> str:
        """Return a stable disclosure fingerprint for the catalog."""
        payload = [
            (
                entry.name,
                entry.description,
                entry.source,
                entry.asset.content_hash if entry.asset is not None else None,
                entry.client.model_dump(mode="json") if entry.client is not None else None,
            )
            for entry in self.list_entries()
        ]
        return hashlib.sha256(repr(payload).encode("utf-8")).hexdigest()
