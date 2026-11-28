# -*- coding: utf-8 -*-
"""Workspace router — list runtime MCP clients, skills, and workspace files."""

import asyncio
import mimetypes
import os
import tempfile
import textwrap
import uuid
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..deps import (
    get_agent_asset_store,
    get_current_user_id,
    get_storage,
    get_workspace_manager,
)
from .._service import AgentAssetStore
from .._service._fixed_mcp_catalog import FixedMCPCatalog
from .._service._fixed_skill_catalog import FixedSkillCatalog
from .._service._session_mcporter import (
    McporterCommandError,
    SessionMcporter,
)
from ..workspace_manager import WorkspaceManagerBase
from ..storage import (
    AgentMCPAsset,
    AgentRecord,
    AgentSkillAsset,
    SandboxGrantResourceType,
    SandboxGrantScope,
    SandboxOperation,
    SandboxPermissionGrant,
    SandboxPermissionRecord,
    StorageBase,
    merge_sandbox_grants,
    normalize_sandbox_grant,
    sandbox_grant_identity,
)
from ...mcp import MCPClient
from ...skill import Skill
from ...tool import DirEntry, LocalBackend
from ...tool._builtin._read import Read
from ...workspace import (
    AgentWorkspaceContext,
    DockerBackend,
    E2BBackend,
    SSHBackend,
    WorkspaceBase,
)

workspace_router = APIRouter(prefix="/workspace", tags=["workspace"])
_DOWNLOAD_CHUNK_SIZE = 1024 * 1024
_REMOTE_ZIP_SCRIPT = textwrap.dedent(
    """
    import os
    import sys
    import zipfile
    from pathlib import Path

    source = Path(sys.argv[1])
    output = Path(sys.argv[2])
    root_name = sys.argv[3]
    allow_missing = sys.argv[4] == "1"

    output.parent.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(
        output,
        "w",
        compression=zipfile.ZIP_DEFLATED,
        strict_timestamps=False,
    ) as zf:
        if not source.exists():
            if not allow_missing:
                raise FileNotFoundError(str(source))
            zf.writestr(root_name.rstrip("/") + "/", b"")
            sys.exit(0)

        if source.is_file():
            zf.write(source, arcname=root_name)
            sys.exit(0)

        zf.writestr(root_name.rstrip("/") + "/", b"")
        for root, dirs, files in os.walk(source):
            root_path = Path(root)
            rel_root = root_path.relative_to(source)
            for dir_name in dirs:
                arcname = (Path(root_name) / rel_root / dir_name).as_posix().rstrip("/") + "/"
                zf.writestr(arcname, b"")
            for file_name in files:
                abs_path = root_path / file_name
                arcname = (Path(root_name) / rel_root / file_name).as_posix()
                zf.write(abs_path, arcname=arcname)
    """,
).strip()


class ToolInfo(BaseModel):
    """The tool info."""

    name: str
    description: str | None = None


class MCPClientStatus(MCPClient):
    """MCPClient enriched with live tool list and health status."""

    connection_status: str = "disconnected"
    connection_error: str | None = None
    connection_error_detail: str | None = None
    is_healthy: bool = False
    tools: list[ToolInfo] = Field(default_factory=list)


def _resolve_managed_mcp_assets(
    asset_store: AgentAssetStore,
    agent_record: AgentRecord,
) -> list[AgentMCPAsset]:
    """Resolve managed MCP package dirs to absolute local paths."""
    return [
        asset.model_copy(update={"dir": asset_store.resolve_dir(asset.dir)})
        for asset in agent_record.data.mcp_assets
    ]


def _resolve_managed_skill_assets(
    asset_store: AgentAssetStore,
    agent_record: AgentRecord,
) -> list[AgentSkillAsset]:
    """Resolve managed skill asset dirs to absolute local paths."""
    return [
        asset.model_copy(update={"dir": asset_store.resolve_dir(asset.dir)})
        for asset in agent_record.data.skills
    ]


def _build_fixed_mcp_catalog(
    *,
    workspace_manager: WorkspaceManagerBase,
    agent_record: AgentRecord,
    resolved_mcp_assets: list[AgentMCPAsset],
) -> FixedMCPCatalog:
    """Build the MCP catalog visible to one session."""
    return FixedMCPCatalog.from_sources(
        default_mcps=workspace_manager.get_default_mcps(),
        agent_mcps=agent_record.data.mcps,
        agent_mcp_assets=resolved_mcp_assets,
    )


def _build_fixed_skill_catalog(
    *,
    workspace_manager: WorkspaceManagerBase,
    resolved_skills: list[AgentSkillAsset],
) -> FixedSkillCatalog:
    """Build the fixed skill catalog visible to one session."""
    return FixedSkillCatalog.from_sources(
        default_skill_paths=workspace_manager.get_default_skill_paths(),
        agent_skills=resolved_skills,
    )


async def _build_mcporter_status(
    session_mcporter: SessionMcporter,
    name: str,
) -> MCPClientStatus:
    """Probe one MCP through session-local mcporter state."""
    client = await session_mcporter.resolve_client(name)
    base = client.model_dump(mode="json")
    try:
        tools = await session_mcporter.use_mcp(name)
    except McporterCommandError as exc:
        detail = exc.stderr.strip() or exc.stdout.strip() or str(exc)
        return MCPClientStatus(
            **base,
            connection_status="failed",
            connection_error=str(exc),
            connection_error_detail=detail,
            is_healthy=False,
            tools=[],
        )

    return MCPClientStatus(
        **base,
        connection_status="connected",
        connection_error=None,
        connection_error_detail=None,
        is_healthy=True,
        tools=[
            ToolInfo(name=tool.name, description=tool.description or None)
            for tool in tools
        ],
    )


class WorkspaceFileEntry(BaseModel):
    """One file or directory inside the current workspace root."""

    name: str
    path: str
    is_dir: bool
    mime_type: str | None = None
    size_bytes: int | None = None
    mtime: float | None = None


class SandboxGrantPayload(BaseModel):
    """Client payload that identifies one sandbox permission grant."""

    resource_type: SandboxGrantResourceType = Field(
        description="Sandbox resource type.",
    )
    pattern: str = Field(
        description="Domain, Unix socket path, or filesystem path pattern to authorize.",
        min_length=1,
    )
    operations: list[SandboxOperation | str] = Field(
        default_factory=list,
        description="Operations allowed for the resource pattern.",
    )


class CreateSandboxPermissionRequest(SandboxGrantPayload):
    """Request body for creating one sandbox permission grant."""

    scope: SandboxGrantScope = Field(
        description="Storage scope for the new grant.",
    )


class UpdateSandboxPermissionRequest(BaseModel):
    """Request body for updating one sandbox permission grant."""

    scope: SandboxGrantScope = Field(
        description="Storage scope for the edited grant.",
    )
    original: SandboxGrantPayload = Field(
        description="Original normalized grant identity to replace.",
    )
    updated: SandboxGrantPayload = Field(
        description="New grant content after editing.",
    )


class DeleteSandboxPermissionRequest(SandboxGrantPayload):
    """Request body for deleting one sandbox permission grant."""

    scope: SandboxGrantScope = Field(
        description="Storage scope for the deleted grant.",
    )


class WorkspaceSandboxPermissionsResponse(BaseModel):
    """All sandbox permission records relevant to one session workspace."""

    workspace: SandboxPermissionRecord
    agent: SandboxPermissionRecord
    user: SandboxPermissionRecord


async def get_workspace_download_user_id(
    x_user_id: str | None = Header(default=None, alias="X-User-ID"),
    user_id: str | None = Query(default=None),
) -> str:
    """Resolve caller identity for browser-native workspace downloads."""
    resolved = x_user_id or user_id
    if not resolved:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="X-User-ID header or user_id query parameter is required.",
        )
    return resolved


async def _resolve_agent_workspace(
    user_id: str,
    agent_id: str,
    session_id: str,
    storage: StorageBase,
    workspace_manager: WorkspaceManagerBase,
) -> tuple[AgentRecord, AgentWorkspaceContext]:
    """Resolve the current agent record and synchronized workspace."""
    agent_record = await storage.get_agent(user_id, agent_id)
    if agent_record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent {agent_id!r} not found.",
        )
    session_record = await storage.get_session_meta(user_id, session_id)
    if session_record is None or session_record.agent_id != agent_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session {session_id!r} not found.",
        )
    workspace = await workspace_manager.get_workspace(
        user_id,
        agent_id,
        session_id,
        session_record.config.workspace_id,
    )
    return agent_record, workspace


async def _resolve_workspace_id_for_session(
    *,
    user_id: str,
    agent_id: str,
    session_id: str,
    storage: StorageBase,
) -> str:
    """Resolve the workspace id for one owned session."""
    session_record = await storage.get_session_meta(user_id, session_id)
    if session_record is None or session_record.agent_id != agent_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session {session_id!r} not found.",
        )
    return session_record.config.workspace_id


def _empty_sandbox_permission_record(
    *,
    user_id: str,
    scope: SandboxGrantScope,
    agent_id: str,
    workspace_id: str,
) -> SandboxPermissionRecord:
    """Build an empty sandbox permission record for one scope."""
    if scope == SandboxGrantScope.USER:
        return SandboxPermissionRecord(
            user_id=user_id,
            scope=scope,
        )
    if scope == SandboxGrantScope.AGENT:
        return SandboxPermissionRecord(
            user_id=user_id,
            scope=scope,
            agent_id=agent_id,
        )
    return SandboxPermissionRecord(
        user_id=user_id,
        scope=scope,
        workspace_id=workspace_id,
    )


async def _load_sandbox_permission_record(
    *,
    user_id: str,
    scope: SandboxGrantScope,
    agent_id: str,
    workspace_id: str,
    storage: StorageBase,
) -> SandboxPermissionRecord:
    """Load one sandbox permission record for a specific scope."""
    if scope == SandboxGrantScope.USER:
        record = await storage.get_sandbox_permissions_for_user(user_id)
    elif scope == SandboxGrantScope.AGENT:
        record = await storage.get_sandbox_permissions_for_agent(user_id, agent_id)
    else:
        record = await storage.get_sandbox_permissions_for_workspace(
            user_id,
            workspace_id,
        )
    return record or _empty_sandbox_permission_record(
        user_id=user_id,
        scope=scope,
        agent_id=agent_id,
        workspace_id=workspace_id,
    )


async def _load_workspace_sandbox_permissions(
    *,
    user_id: str,
    agent_id: str,
    session_id: str,
    storage: StorageBase,
) -> WorkspaceSandboxPermissionsResponse:
    """Load sandbox permission records for workspace, agent, and user scopes."""
    workspace_id = await _resolve_workspace_id_for_session(
        user_id=user_id,
        agent_id=agent_id,
        session_id=session_id,
        storage=storage,
    )
    workspace_record = await _load_sandbox_permission_record(
        user_id=user_id,
        scope=SandboxGrantScope.WORKSPACE,
        agent_id=agent_id,
        workspace_id=workspace_id,
        storage=storage,
    )
    agent_record = await _load_sandbox_permission_record(
        user_id=user_id,
        scope=SandboxGrantScope.AGENT,
        agent_id=agent_id,
        workspace_id=workspace_id,
        storage=storage,
    )
    user_record = await _load_sandbox_permission_record(
        user_id=user_id,
        scope=SandboxGrantScope.USER,
        agent_id=agent_id,
        workspace_id=workspace_id,
        storage=storage,
    )
    return WorkspaceSandboxPermissionsResponse(
        workspace=workspace_record,
        agent=agent_record,
        user=user_record,
    )


def _normalize_sandbox_permission_payload(
    *,
    payload: SandboxGrantPayload,
    scope: SandboxGrantScope,
    created_by: str | None,
) -> SandboxPermissionGrant:
    """Normalize one sandbox permission payload into storage shape."""
    try:
        return normalize_sandbox_grant(
            resource_type=payload.resource_type,
            scope=scope,
            pattern=payload.pattern,
            operations=payload.operations,
            created_by=created_by,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


def _replace_sandbox_grant(
    *,
    record: SandboxPermissionRecord,
    original: SandboxPermissionGrant,
    updated: SandboxPermissionGrant,
) -> SandboxPermissionRecord:
    """Replace one grant in-place by grant identity."""
    original_identity = sandbox_grant_identity(original)
    next_grants: list[SandboxPermissionGrant] = []
    matched = False
    for grant in record.grants:
        if sandbox_grant_identity(grant) == original_identity:
            matched = True
            continue
        next_grants.append(grant)
    if not matched:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Sandbox permission rule not found.",
        )
    record.grants = merge_sandbox_grants(next_grants, [updated])
    return record


def _delete_sandbox_grant(
    *,
    record: SandboxPermissionRecord,
    target: SandboxPermissionGrant,
) -> SandboxPermissionRecord:
    """Delete one grant from a record by identity."""
    target_identity = sandbox_grant_identity(target)
    next_grants = [
        grant
        for grant in record.grants
        if sandbox_grant_identity(grant) != target_identity
    ]
    if len(next_grants) == len(record.grants):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Sandbox permission rule not found.",
        )
    record.grants = next_grants
    return record


def _workspace_root_path(workspace: WorkspaceBase) -> str:
    """Return the current workspace root path."""
    return workspace.get_backend().normpath(workspace.workdir)


def _normalize_relative_workspace_path(
    workspace: WorkspaceBase,
    raw_path: str,
) -> str:
    """Normalize a workspace-relative path and reject directory traversal."""
    backend = workspace.get_backend()
    candidate = (raw_path or "").strip().replace("\\", "/")
    if candidate in ("", "."):
        return ""
    if backend.isabs(candidate):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Workspace path must be relative.",
        )
    normalized = backend.normpath(candidate)
    if normalized in ("", "."):
        return ""
    if normalized == ".." or normalized.startswith("../"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Workspace path escapes the workspace root.",
        )
    return normalized


def _resolve_workspace_target_path(
    workspace: WorkspaceBase,
    relative_path: str,
) -> tuple[str, str]:
    """Resolve one workspace-relative path to an absolute backend path."""
    backend = workspace.get_backend()
    workspace_root = _workspace_root_path(workspace)
    normalized = _normalize_relative_workspace_path(workspace, relative_path)
    resolved = workspace_root
    if normalized:
        resolved = backend.normpath(backend.join_path(workspace_root, normalized))
    if resolved != workspace_root and not resolved.startswith(workspace_root.rstrip("/") + "/"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Workspace path escapes the workspace root.",
        )
    return workspace_root, resolved


def _workspace_download_filename(
    relative_path: str,
    *,
    is_dir: bool,
    session_id: str,
) -> str:
    """Build the browser-visible filename for one workspace download."""
    if not relative_path:
        return f"workspace-{session_id}.zip"
    name = Path(relative_path).name or f"workspace-{session_id}"
    return f"{name}.zip" if is_dir else name


def _workspace_zip_root_name(relative_path: str, session_id: str) -> str:
    """Build the archive root directory name."""
    if not relative_path:
        return f"workspace-{session_id}"
    return Path(relative_path).name or f"workspace-{session_id}"


def _text_like_media_type(path: str) -> str | None:
    """Return textual media type hints similar to the Read tool."""
    media_type, _ = mimetypes.guess_type(path)
    suffix = Path(path).suffix.lower()
    if media_type is not None and (
        media_type.startswith("image/")
        or media_type.startswith("text/")
        or media_type == "application/xml"
        or media_type == "application/javascript"
        or media_type == "application/x-javascript"
        or media_type == "application/yaml"
        or media_type == "application/x-yaml"
        or media_type == "application/toml"
        or media_type == "application/json"
        or media_type == "application/ld+json"
        or media_type.endswith("+json")
        or media_type.endswith("+xml")
    ):
        return media_type
    if suffix in {".md", ".markdown"}:
        return "text/markdown"
    if suffix in {".json", ".jsonl"}:
        return "application/json"
    return None


async def _read_preview_sample(workspace: WorkspaceBase, path: str) -> bytes:
    """Read a small byte sample for text/binary sniffing."""
    async for chunk in workspace.get_backend().read_stream(path, chunk_size=4096):
        return chunk
    return b""


async def _preview_media_type(
    workspace: WorkspaceBase,
    path: str,
    display_name: str,
) -> str | None:
    """Return previewable media type for one file path, if supported."""
    sample = await _read_preview_sample(workspace, path)
    return _preview_media_type_from_sample(display_name, sample)


def _preview_media_type_from_sample(
    display_name: str,
    sample: bytes,
) -> str | None:
    """Return previewable media type for one file sample, if supported."""
    media_type = _text_like_media_type(display_name)
    if media_type is not None and media_type.startswith("image/"):
        return media_type

    if Read._is_binary_file(sample, media_type):
        return None
    return media_type or "text/plain"


async def _entry_to_response(
    workspace: WorkspaceBase,
    parent_relative_path: str,
    parent_path: str,
    entry: DirEntry,
) -> WorkspaceFileEntry:
    """Convert one backend directory entry to API response shape."""
    entry_path = (
        f"{parent_relative_path}/{entry.name}"
        if parent_relative_path
        else entry.name
    )
    mime_type = None
    if not entry.is_dir:
        mime_type = await _preview_media_type(
            workspace,
            workspace.get_backend().join_path(parent_path, entry.name),
            entry.name,
        )
    return WorkspaceFileEntry(
        name=entry.name,
        path=entry_path,
        is_dir=entry.is_dir,
        mime_type=mime_type,
        size_bytes=entry.size_bytes,
        mtime=entry.mtime,
    )


def _entry_with_sample_to_response(
    parent_relative_path: str,
    entry: DirEntry,
    sample: bytes | None,
) -> WorkspaceFileEntry:
    """Convert one directory entry plus preview sample to API response shape."""
    entry_path = (
        f"{parent_relative_path}/{entry.name}"
        if parent_relative_path
        else entry.name
    )
    mime_type = None
    if not entry.is_dir:
        mime_type = _preview_media_type_from_sample(entry.name, sample or b"")
    return WorkspaceFileEntry(
        name=entry.name,
        path=entry_path,
        is_dir=entry.is_dir,
        mime_type=mime_type,
        size_bytes=entry.size_bytes,
        mtime=entry.mtime,
    )


async def _stream_backend_file(
    workspace: WorkspaceBase,
    path: str,
    cleanup: Callable[[], Awaitable[None]] | None = None,
) -> AsyncIterator[bytes]:
    """Yield file bytes from one backend and clean up afterwards."""
    try:
        async for chunk in workspace.get_backend().read_stream(
            path,
            chunk_size=_DOWNLOAD_CHUNK_SIZE,
        ):
            yield chunk
    finally:
        if cleanup is not None:
            try:
                await cleanup()
            except Exception:
                pass


async def _cleanup_local_path(path: str) -> None:
    """Delete one local temporary file."""
    await asyncio.to_thread(os.remove, path)


async def _cleanup_remote_temp_zip(workspace: WorkspaceBase, path: str) -> None:
    """Delete one remote temporary zip file."""
    await workspace.get_backend().exec_shell(["rm", "-f", path])


async def _build_local_zip(
    source_path: str,
    archive_root: str,
    *,
    allow_missing: bool,
) -> str:
    """Create one local temporary zip file and return its path."""

    def _write_zip() -> str:
        fd, temp_path = tempfile.mkstemp(
            prefix="agentscope-workspace-download-",
            suffix=".zip",
        )
        os.close(fd)
        source = Path(source_path)
        try:
            with zipfile.ZipFile(
                temp_path,
                "w",
                compression=zipfile.ZIP_DEFLATED,
                strict_timestamps=False,
            ) as zf:
                if not source.exists():
                    if not allow_missing:
                        raise FileNotFoundError(source_path)
                    zf.writestr(archive_root.rstrip("/") + "/", b"")
                    return temp_path
                if source.is_file():
                    zf.write(source, arcname=archive_root)
                    return temp_path
                zf.writestr(archive_root.rstrip("/") + "/", b"")
                for root, dirs, files in os.walk(source):
                    root_path = Path(root)
                    rel_root = root_path.relative_to(source)
                    for dir_name in dirs:
                        arcname = (
                            (Path(archive_root) / rel_root / dir_name)
                            .as_posix()
                            .rstrip("/")
                            + "/"
                        )
                        zf.writestr(arcname, b"")
                    for file_name in files:
                        abs_path = root_path / file_name
                        arcname = (Path(archive_root) / rel_root / file_name).as_posix()
                        zf.write(abs_path, arcname=arcname)
        except Exception:
            try:
                os.remove(temp_path)
            except OSError:
                pass
            raise
        return temp_path

    return await asyncio.to_thread(_write_zip)


async def _build_remote_zip(
    workspace: WorkspaceBase,
    source_path: str,
    archive_root: str,
    *,
    allow_missing: bool,
) -> str:
    """Create one zip file inside the remote workspace runtime."""
    temp_path = f"/tmp/agentscope-workspace-download-{uuid.uuid4().hex}.zip"
    result = await workspace.get_backend().exec_shell(
        [
            "python3",
            "-c",
            _REMOTE_ZIP_SCRIPT,
            source_path,
            temp_path,
            archive_root,
            "1" if allow_missing else "0",
        ],
    )
    if not result.ok():
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=stderr or "Failed to create workspace archive.",
        )
    return temp_path


async def _build_project_zip(
    workspace: WorkspaceBase,
    source_path: str,
    archive_root: str,
    *,
    allow_missing: bool,
) -> tuple[str, Callable[[], Awaitable[None]]]:
    """Create a temporary workspace zip and return its path plus cleanup hook."""
    backend = workspace.get_backend()
    if isinstance(backend, LocalBackend):
        zip_path = await _build_local_zip(
            source_path,
            archive_root,
            allow_missing=allow_missing,
        )
        return zip_path, lambda: _cleanup_local_path(zip_path)
    if isinstance(backend, (DockerBackend, E2BBackend, SSHBackend)):
        zip_path = await _build_remote_zip(
            workspace,
            source_path,
            archive_root,
            allow_missing=allow_missing,
        )
        return zip_path, lambda: _cleanup_remote_temp_zip(workspace, zip_path)
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=f"Unsupported backend type: {type(backend).__name__}.",
    )


# ---------------------------------------------------------------------------
# MCP endpoints
# ---------------------------------------------------------------------------


@workspace_router.get("/mcp")
async def list_mcps(
    agent_id: str = Query(...),
    session_id: str = Query(...),
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
    workspace_manager: WorkspaceManagerBase = Depends(get_workspace_manager),
    asset_store: AgentAssetStore = Depends(get_agent_asset_store),
) -> list[MCPClientStatus]:
    """Return session-scoped MCP status via mcporter."""
    agent_record, workspace = await _resolve_agent_workspace(
        user_id,
        agent_id,
        session_id,
        storage,
        workspace_manager,
    )
    resolved_mcp_assets = _resolve_managed_mcp_assets(asset_store, agent_record)
    catalog = _build_fixed_mcp_catalog(
        workspace_manager=workspace_manager,
        agent_record=agent_record,
        resolved_mcp_assets=resolved_mcp_assets,
    )
    session_mcporter = SessionMcporter(
        workspace=workspace,
        session_id=session_id,
        catalog=catalog,
    )
    return [
        await _build_mcporter_status(session_mcporter, entry.name)
        for entry in catalog.list_entries()
    ]


@workspace_router.post("/mcp/{name}/reconnect")
async def reconnect_mcp(
    name: str,
    agent_id: str = Query(...),
    session_id: str = Query(...),
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
    workspace_manager: WorkspaceManagerBase = Depends(get_workspace_manager),
    asset_store: AgentAssetStore = Depends(get_agent_asset_store),
) -> MCPClientStatus:
    """Re-probe one MCP in the current session via mcporter."""
    agent_record, workspace = await _resolve_agent_workspace(
        user_id,
        agent_id,
        session_id,
        storage,
        workspace_manager,
    )
    resolved_mcp_assets = _resolve_managed_mcp_assets(asset_store, agent_record)
    catalog = _build_fixed_mcp_catalog(
        workspace_manager=workspace_manager,
        agent_record=agent_record,
        resolved_mcp_assets=resolved_mcp_assets,
    )
    if catalog.get_entry(name) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"MCP {name!r} not found.",
        )
    session_mcporter = SessionMcporter(
        workspace=workspace,
        session_id=session_id,
        catalog=catalog,
    )
    return await _build_mcporter_status(session_mcporter, name)


# ---------------------------------------------------------------------------
# Skill endpoints
# ---------------------------------------------------------------------------


@workspace_router.get("/skill")
async def list_skills(
    agent_id: str = Query(...),
    session_id: str = Query(...),
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
    workspace_manager: WorkspaceManagerBase = Depends(get_workspace_manager),
    asset_store: AgentAssetStore = Depends(get_agent_asset_store),
) -> list[Skill]:
    """Return all fixed skills disclosed to the session."""
    agent_record, _workspace = await _resolve_agent_workspace(
        user_id,
        agent_id,
        session_id,
        storage,
        workspace_manager,
    )
    resolved_skills = _resolve_managed_skill_assets(asset_store, agent_record)
    catalog = _build_fixed_skill_catalog(
        workspace_manager=workspace_manager,
        resolved_skills=resolved_skills,
    )
    return [
        Skill(
            name=entry.name,
            description=entry.description,
            dir=entry.dir,
            markdown="",
            content_hash=entry.content_hash,
        )
        for entry in catalog.list_entries()
    ]


# ---------------------------------------------------------------------------
# Sandbox permission endpoints
# ---------------------------------------------------------------------------


@workspace_router.get("/sandbox-permissions")
async def list_sandbox_permissions(
    agent_id: str = Query(...),
    session_id: str = Query(...),
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
) -> WorkspaceSandboxPermissionsResponse:
    """Return sandbox permission records for all scopes relevant to one session."""
    return await _load_workspace_sandbox_permissions(
        user_id=user_id,
        agent_id=agent_id,
        session_id=session_id,
        storage=storage,
    )


@workspace_router.post("/sandbox-permissions")
async def create_sandbox_permission(
    body: CreateSandboxPermissionRequest,
    agent_id: str = Query(...),
    session_id: str = Query(...),
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
) -> SandboxPermissionRecord:
    """Create one sandbox permission rule inside the selected scope."""
    workspace_id = await _resolve_workspace_id_for_session(
        user_id=user_id,
        agent_id=agent_id,
        session_id=session_id,
        storage=storage,
    )
    record = await _load_sandbox_permission_record(
        user_id=user_id,
        scope=body.scope,
        agent_id=agent_id,
        workspace_id=workspace_id,
        storage=storage,
    )
    grant = _normalize_sandbox_permission_payload(
        payload=SandboxGrantPayload(
            resource_type=body.resource_type,
            pattern=body.pattern,
            operations=body.operations,
        ),
        scope=body.scope,
        created_by=user_id,
    )
    record.grants = merge_sandbox_grants(record.grants, [grant])
    return await storage.upsert_sandbox_permissions(record)


@workspace_router.patch("/sandbox-permissions")
async def update_sandbox_permission(
    body: UpdateSandboxPermissionRequest,
    agent_id: str = Query(...),
    session_id: str = Query(...),
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
) -> SandboxPermissionRecord:
    """Update one sandbox permission rule inside the selected scope."""
    workspace_id = await _resolve_workspace_id_for_session(
        user_id=user_id,
        agent_id=agent_id,
        session_id=session_id,
        storage=storage,
    )
    record = await _load_sandbox_permission_record(
        user_id=user_id,
        scope=body.scope,
        agent_id=agent_id,
        workspace_id=workspace_id,
        storage=storage,
    )
    original = _normalize_sandbox_permission_payload(
        payload=body.original,
        scope=body.scope,
        created_by=None,
    )

    existing_created_by = user_id
    original_identity = sandbox_grant_identity(original)
    for grant in record.grants:
        if sandbox_grant_identity(grant) == original_identity:
            existing_created_by = grant.created_by or user_id
            break

    updated = _normalize_sandbox_permission_payload(
        payload=body.updated,
        scope=body.scope,
        created_by=existing_created_by,
    )
    _replace_sandbox_grant(
        record=record,
        original=original,
        updated=updated,
    )
    return await storage.upsert_sandbox_permissions(record)


@workspace_router.post("/sandbox-permissions/delete")
async def delete_sandbox_permission(
    body: DeleteSandboxPermissionRequest,
    agent_id: str = Query(...),
    session_id: str = Query(...),
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
) -> SandboxPermissionRecord:
    """Delete one sandbox permission rule from the selected scope."""
    workspace_id = await _resolve_workspace_id_for_session(
        user_id=user_id,
        agent_id=agent_id,
        session_id=session_id,
        storage=storage,
    )
    record = await _load_sandbox_permission_record(
        user_id=user_id,
        scope=body.scope,
        agent_id=agent_id,
        workspace_id=workspace_id,
        storage=storage,
    )
    target = _normalize_sandbox_permission_payload(
        payload=SandboxGrantPayload(
            resource_type=body.resource_type,
            pattern=body.pattern,
            operations=body.operations,
        ),
        scope=body.scope,
        created_by=None,
    )
    _delete_sandbox_grant(record=record, target=target)
    return await storage.upsert_sandbox_permissions(record)


# ---------------------------------------------------------------------------
# Workspace file endpoints
# ---------------------------------------------------------------------------


@workspace_router.get("/files")
async def list_workspace_files(
    agent_id: str = Query(...),
    session_id: str = Query(...),
    path: str = Query(default=""),
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
    workspace_manager: WorkspaceManagerBase = Depends(get_workspace_manager),
) -> list[WorkspaceFileEntry]:
    """Return one directory level from the current workspace root."""
    _, workspace = await _resolve_agent_workspace(
        user_id,
        agent_id,
        session_id,
        storage,
        workspace_manager,
    )
    relative_path = _normalize_relative_workspace_path(workspace, path)
    workspace_root, target_path = _resolve_workspace_target_path(workspace, relative_path)
    backend = workspace.get_backend()

    optimized_scandir = getattr(backend, "scandir_with_samples", None)
    if callable(optimized_scandir):
        try:
            entries_with_samples = await optimized_scandir(target_path, sample_size=4096)
        except FileNotFoundError:
            if relative_path:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Workspace directory not found.",
                ) from None
            return []
        except NotADirectoryError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Workspace directory not found.",
            ) from None

        entries_with_samples.sort(
            key=lambda item: (not item.entry.is_dir, item.entry.name.lower()),
        )
        return [
            _entry_with_sample_to_response(
                relative_path,
                item.entry,
                item.sample_bytes,
            )
            for item in entries_with_samples
        ]

    if not await backend.is_dir(workspace_root):
        if relative_path:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Workspace directory not found.",
            )
        return []
    if relative_path and not await backend.is_dir(target_path):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workspace directory not found.",
        )

    try:
        entries = await backend.scandir(target_path)
    except FileNotFoundError:
        if relative_path:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Workspace directory not found.",
            ) from None
        return []

    entries.sort(key=lambda item: (not item.is_dir, item.name.lower()))
    return [
        await _entry_to_response(workspace, relative_path, target_path, entry)
        for entry in entries
    ]


@workspace_router.get("/files/download")
async def download_workspace_file(
    agent_id: str = Query(...),
    session_id: str = Query(...),
    path: str = Query(default=""),
    user_id: str = Depends(get_workspace_download_user_id),
    storage: StorageBase = Depends(get_storage),
    workspace_manager: WorkspaceManagerBase = Depends(get_workspace_manager),
) -> StreamingResponse:
    """Download one workspace file or one zipped workspace directory."""
    _, workspace = await _resolve_agent_workspace(
        user_id,
        agent_id,
        session_id,
        storage,
        workspace_manager,
    )
    relative_path = _normalize_relative_workspace_path(workspace, path)
    workspace_root, target_path = _resolve_workspace_target_path(workspace, relative_path)
    backend = workspace.get_backend()
    workspace_root_exists = await backend.is_dir(workspace_root)

    if relative_path:
        target_stat = await backend.stat(target_path)
        if target_stat is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Workspace file or directory not found.",
            )
    else:
        target_stat = await backend.stat(workspace_root)

    is_dir = target_stat.is_dir if target_stat is not None else True
    filename = _workspace_download_filename(
        relative_path,
        is_dir=is_dir,
        session_id=session_id,
    )
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
    }

    if not is_dir:
        media_type, _ = mimetypes.guess_type(filename)
        return StreamingResponse(
            _stream_backend_file(workspace, target_path),
            media_type=media_type or "application/octet-stream",
            headers=headers,
        )

    zip_path, cleanup = await _build_project_zip(
        workspace,
        workspace_root if not relative_path else target_path,
        _workspace_zip_root_name(relative_path, session_id),
        allow_missing=not relative_path and not workspace_root_exists,
    )
    return StreamingResponse(
        _stream_backend_file(workspace, zip_path, cleanup=cleanup),
        media_type="application/zip",
        headers=headers,
    )


@workspace_router.get("/files/preview")
async def preview_workspace_file(
    agent_id: str = Query(...),
    session_id: str = Query(...),
    path: str = Query(...),
    user_id: str = Depends(get_workspace_download_user_id),
    storage: StorageBase = Depends(get_storage),
    workspace_manager: WorkspaceManagerBase = Depends(get_workspace_manager),
) -> StreamingResponse:
    """Preview one text or image file from the workspace root."""
    _, workspace = await _resolve_agent_workspace(
        user_id,
        agent_id,
        session_id,
        storage,
        workspace_manager,
    )
    relative_path = _normalize_relative_workspace_path(workspace, path)
    if not relative_path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Preview path must point to a file.",
        )

    _, target_path = _resolve_workspace_target_path(workspace, relative_path)
    backend = workspace.get_backend()
    optimized_stat = getattr(backend, "stat_with_sample", None)
    if callable(optimized_stat):
        try:
            preview_stat = await optimized_stat(target_path, sample_size=4096)
        except IsADirectoryError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Workspace file not found.",
            ) from None
        target_stat = preview_stat.entry
        sample = preview_stat.sample_bytes or b""
    else:
        target_stat = await backend.stat(target_path)
        if target_stat is None or target_stat.is_dir:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Workspace file not found.",
            )
        sample = await _read_preview_sample(workspace, target_path)

    if target_stat is None or target_stat.is_dir:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workspace file not found.",
        )

    media_type = _preview_media_type_from_sample(
        Path(relative_path).name,
        sample,
    )
    if media_type is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only text files and images support preview.",
        )

    headers = {
        "Content-Disposition": (
            f"inline; filename*=UTF-8''{quote(Path(relative_path).name or 'preview')}"
        ),
    }
    return StreamingResponse(
        _stream_backend_file(workspace, target_path),
        media_type=media_type,
        headers=headers,
    )
