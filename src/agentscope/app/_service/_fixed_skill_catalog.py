# -*- coding: utf-8 -*-
"""Catalog of fixed skills disclosed independently of workspace state."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import frontmatter

from ..._utils._fs import _hash_directory
from ..storage import AgentSkillAsset


@dataclass(frozen=True, slots=True)
class FixedSkillEntry:
    """One fixed skill available from config-managed sources."""

    name: str
    description: str
    dir: str
    content_hash: str
    source: str


class FixedSkillCatalog:
    """Resolve and read fixed skills from manager and agent config."""

    def __init__(self, entries: list[FixedSkillEntry]) -> None:
        deduped: dict[str, FixedSkillEntry] = {}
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
        default_skill_paths: list[str] | None = None,
        agent_skills: list[AgentSkillAsset] | None = None,
    ) -> "FixedSkillCatalog":
        """Build one catalog from manager defaults and agent config."""
        entries: list[FixedSkillEntry] = []
        for path in default_skill_paths or []:
            entry = cls._load_default_skill(path)
            if entry is not None:
                entries.append(entry)
        for skill in agent_skills or []:
            entries.append(
                FixedSkillEntry(
                    name=skill.name,
                    description=skill.description,
                    dir=os.path.abspath(skill.dir),
                    content_hash=skill.content_hash,
                    source="agent",
                ),
            )
        return cls(entries)

    @staticmethod
    def _load_default_skill(
        skill_dir: str,
    ) -> FixedSkillEntry | None:
        """Load one manager-default skill from disk."""
        skill_dir = os.path.abspath(skill_dir)
        skill_md_path = os.path.join(skill_dir, "SKILL.md")
        if not os.path.isfile(skill_md_path):
            return None
        with open(skill_md_path, "r", encoding="utf-8") as file_obj:
            raw = file_obj.read()
        doc = frontmatter.loads(raw)
        name = doc.get("name")
        description = doc.get("description")
        if not isinstance(name, str) or not name.strip():
            return None
        if not isinstance(description, str):
            return None
        return FixedSkillEntry(
            name=name.strip(),
            description=description.strip(),
            dir=skill_dir,
            content_hash=_hash_directory(skill_dir),
            source="manager",
        )

    def list_entries(self) -> list[FixedSkillEntry]:
        """Return entries in stable order."""
        return list(self._entries.values())

    def get_entry(self, name: str) -> FixedSkillEntry | None:
        """Return one skill entry by exact name."""
        return self._entries.get(name)

    @property
    def fingerprint(self) -> str:
        """Return the stable disclosure fingerprint for this catalog."""
        payload = [
            (
                entry.name,
                entry.description,
                entry.content_hash,
                entry.source,
            )
            for entry in self.list_entries()
        ]
        return hashlib.sha256(repr(payload).encode("utf-8")).hexdigest()

    def read_file(
        self,
        skill_name: str,
        *,
        relative_path: str = "SKILL.md",
    ) -> tuple[FixedSkillEntry, str, str]:
        """Read one text file within a fixed skill directory."""
        entry = self.get_entry(skill_name)
        if entry is None:
            raise KeyError(skill_name)

        normalized = str(PurePosixPath(relative_path or "SKILL.md"))
        normalized = normalized.lstrip("/")
        if normalized in {"", "."}:
            normalized = "SKILL.md"
        pure = PurePosixPath(normalized)
        if any(part == ".." for part in pure.parts):
            raise ValueError("relative_path must stay inside the skill directory.")

        target_path = os.path.abspath(os.path.join(entry.dir, *pure.parts))
        skill_root = os.path.abspath(entry.dir)
        if target_path != skill_root and not target_path.startswith(
            skill_root.rstrip(os.sep) + os.sep,
        ):
            raise ValueError("relative_path must stay inside the skill directory.")
        if not os.path.isfile(target_path):
            raise FileNotFoundError(normalized)

        with open(target_path, "r", encoding="utf-8") as file_obj:
            content = file_obj.read()
        relative_display_path = Path(target_path).relative_to(skill_root).as_posix()
        return entry, relative_display_path, content
