# -*- coding: utf-8 -*-
"""Shared workspace runtime layout helpers."""

from __future__ import annotations

import sys
import uuid

from ..tool._builtin._backend import BackendBase, LocalBackend

RUNTIME_DIR_NAME = ".runtime"
RUNTIME_HELPERS_DIR_NAME = "helpers"
RUNTIME_CACHE_DIR_NAME = "cache"
RUNTIME_SKILLS_CACHE_DIR_NAME = "skills"
RUNTIME_MCPS_CACHE_DIR_NAME = "mcps"
RUNTIME_SESSIONS_DIR_NAME = "sessions"
RUNTIME_CACHE_HASH_LENGTH = 16


def _short_content_hash(content_hash: str) -> str:
    """Return the stable short hash used in runtime cache directory names."""
    normalized = (content_hash or "").strip()
    if not normalized:
        return "unknown"
    return normalized[:RUNTIME_CACHE_HASH_LENGTH]


def runtime_root(backend: BackendBase, workdir: str) -> str:
    """Return the runtime root under one workspace."""
    return backend.join_path(workdir, RUNTIME_DIR_NAME)


def runtime_helpers_dir(backend: BackendBase, workdir: str) -> str:
    """Return the helper directory under one workspace."""
    return backend.join_path(
        runtime_root(backend, workdir),
        RUNTIME_HELPERS_DIR_NAME,
    )


def runtime_cache_dir(backend: BackendBase, workdir: str) -> str:
    """Return the shared cache directory under one workspace."""
    return backend.join_path(
        runtime_root(backend, workdir),
        RUNTIME_CACHE_DIR_NAME,
    )


def runtime_skill_cache_root(backend: BackendBase, workdir: str) -> str:
    """Return the shared skill cache root under one workspace."""
    return backend.join_path(
        runtime_cache_dir(backend, workdir),
        RUNTIME_SKILLS_CACHE_DIR_NAME,
    )


def runtime_mcp_cache_root(backend: BackendBase, workdir: str) -> str:
    """Return the shared MCP cache root under one workspace."""
    return backend.join_path(
        runtime_cache_dir(backend, workdir),
        RUNTIME_MCPS_CACHE_DIR_NAME,
    )


def runtime_sessions_root(backend: BackendBase, workdir: str) -> str:
    """Return the runtime session root under one workspace."""
    return backend.join_path(
        runtime_root(backend, workdir),
        RUNTIME_SESSIONS_DIR_NAME,
    )


def runtime_session_dir(
    backend: BackendBase,
    workdir: str,
    session_id: str,
) -> str:
    """Return one runtime session directory."""
    return backend.join_path(
        runtime_sessions_root(backend, workdir),
        session_id,
    )


def runtime_mcporter_config_path(
    backend: BackendBase,
    workdir: str,
    session_id: str,
) -> str:
    """Return the mcporter config path for one session."""
    return backend.join_path(
        runtime_session_dir(backend, workdir, session_id),
        "config",
        "mcporter.json",
    )


def runtime_glob_helper_path(
    backend: BackendBase,
    workdir: str,
) -> str:
    """Return the workspace-local glob helper path."""
    return backend.join_path(
        runtime_helpers_dir(backend, workdir),
        "_glob_helper.py",
    )


def runtime_agentscope_home_glob_helper_path(
    backend: BackendBase,
    agentscope_home: str,
) -> str:
    """Return the runtime glob helper path under AGENTSCOPE_HOME."""
    return backend.join_path(
        agentscope_home,
        RUNTIME_DIR_NAME,
        RUNTIME_HELPERS_DIR_NAME,
        "_glob_helper.py",
    )


def runtime_skill_cache_dir(
    backend: BackendBase,
    workdir: str,
    skill_name: str,
    content_hash: str,
) -> str:
    """Return the cache directory for one versioned skill."""
    return backend.join_path(
        runtime_skill_cache_root(backend, workdir),
        f"{skill_name}-{_short_content_hash(content_hash)}",
    )


def runtime_mcp_cache_dir(
    backend: BackendBase,
    workdir: str,
    mcp_name: str,
    content_hash: str,
) -> str:
    """Return the cache directory for one versioned MCP asset."""
    return backend.join_path(
        runtime_mcp_cache_root(backend, workdir),
        f"{mcp_name}-{_short_content_hash(content_hash)}",
    )


async def ensure_runtime_dirs(backend: BackendBase, workdir: str) -> None:
    """Create the shared runtime directory tree for one workspace."""
    await backend.ensure_dir(runtime_root(backend, workdir))
    await backend.ensure_dir(runtime_helpers_dir(backend, workdir))
    await backend.ensure_dir(runtime_cache_dir(backend, workdir))
    await backend.ensure_dir(runtime_skill_cache_root(backend, workdir))
    await backend.ensure_dir(runtime_mcp_cache_root(backend, workdir))
    await backend.ensure_dir(runtime_sessions_root(backend, workdir))


def _temp_sibling_path(backend: BackendBase, path: str) -> str:
    """Return a hidden temp path in the same parent directory."""
    return backend.join_path(
        backend.dirname(path),
        f".{backend.basename(path)}.tmp-{uuid.uuid4().hex}",
    )


def _python_command_for_backend(backend: BackendBase) -> list[str]:
    """Return a Python command suitable for one backend."""
    if isinstance(backend, LocalBackend):
        return [sys.executable]
    return ["python3"]


async def write_file_atomic(
    backend: BackendBase,
    path: str,
    data: bytes,
) -> None:
    """Write one file atomically via a temp sibling and replace."""
    parent = backend.dirname(path)
    if parent:
        await backend.ensure_dir(parent)
    temp_path = _temp_sibling_path(backend, path)
    await backend.write_file(temp_path, data)
    result = await backend.exec_shell(
        [
            *_python_command_for_backend(backend),
            "-c",
            (
                "import os, sys\n"
                "os.replace(sys.argv[1], sys.argv[2])\n"
            ),
            temp_path,
            path,
        ],
    )
    if result.ok():
        return
    await backend.delete_path(temp_path)
    raise OSError(
        result.stderr.decode("utf-8", errors="replace").strip()
        or f"failed to atomically replace file: {path}"
    )


async def materialize_uploaded_dir(
    backend: BackendBase,
    source_dir: str,
    target_dir: str,
) -> str:
    """Upload one local directory once and publish it atomically."""
    if await backend.is_dir(target_dir):
        return target_dir

    parent = backend.dirname(target_dir)
    if parent:
        await backend.ensure_dir(parent)
    temp_dir = _temp_sibling_path(backend, target_dir)
    await backend.upload_directory(source_dir, temp_dir)
    result = await backend.exec_shell(
        [
            *_python_command_for_backend(backend),
            "-c",
            (
                "import os, shutil, sys\n"
                "src, dst = sys.argv[1], sys.argv[2]\n"
                "if os.path.exists(dst):\n"
                "    shutil.rmtree(src, ignore_errors=True)\n"
                "    raise SystemExit(0)\n"
                "try:\n"
                "    os.rename(src, dst)\n"
                "except OSError:\n"
                "    if os.path.exists(dst):\n"
                "        shutil.rmtree(src, ignore_errors=True)\n"
                "        raise SystemExit(0)\n"
                "    raise\n"
            ),
            temp_dir,
            target_dir,
        ],
    )
    if result.ok():
        return target_dir
    await backend.delete_path(temp_dir)
    raise OSError(
        result.stderr.decode("utf-8", errors="replace").strip()
        or f"failed to publish directory: {target_dir}"
    )
