# -*- coding: utf-8 -*-
"""DockerWorkspace — sandboxed workspace backed by a Docker container."""
import asyncio
import json
import os
import shlex
import shutil
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Any

from ..._logging import logger
from ...tool import ToolBase
from .._base import WorkspaceBase
from .._utils import DEFAULT_WORKSPACE_INSTRUCTIONS
from ._docker_backend import DockerBackend
from ._make_dockerfile import (
    AGENTSCOPE_HOME,
    CONTAINER_DATA_DIR,
    CONTAINER_SESSIONS_DIR,
    CONTAINER_WORKDIR,
    DEFAULT_BASE_IMAGE,
    prepare_build_context,
)

# ── small helpers ──────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _ExecResult:
    """Result of running a command inside the container via ``docker exec``.

    Attributes:
        exit_code: Process exit code from the container.
            ``-1`` indicates the exec call timed out or the engine
            failed to report a code.
        stdout: Raw bytes captured from the command's stdout
            (channel ``1`` of the docker exec stream).
        stderr: Raw bytes captured from the command's stderr
            (channel ``2`` of the docker exec stream).
    """

    exit_code: int
    stdout: bytes
    stderr: bytes

    def ok(self) -> bool:
        """Return ``True`` iff the command exited with code ``0``."""
        return self.exit_code == 0


# ── the workspace ──────────────────────────────────────────────────


class DockerWorkspace(WorkspaceBase):
    """Workspace backed by a Docker container.
    """

    def __init__(
        self,
        *,
        workspace_id: str | None = None,
        base_image: str = DEFAULT_BASE_IMAGE,
        host_workdir: str | None = None,
        node_version: str | None = "24",
        extra_pip: list[str] | None = None,
        env: dict[str, str] | None = None,
        instructions: str = DEFAULT_WORKSPACE_INSTRUCTIONS,
        **kwargs: Any,
    ) -> None:
        """Construct a :class:`DockerWorkspace`.

        The workspace is *not* started here; call :meth:`initialize`
        (or use the workspace as an ``async`` context manager).

        Args:
            workspace_id (`str | None`, optional):
                Existing workspace identifier to adopt. ``None``
                generates a fresh UUID. When the same
                ``workspace_id`` is paired with a persistent
                ``workdir``, restarts are stable across processes.
            base_image (`str`, defaults to `DEFAULT_BASE_IMAGE`):
                Base Docker image. Must provide ``python3`` in
                ``$PATH`` (e.g. ``"python:3.11-slim"``). The image is
                rebuilt on top of this base via the dynamic
                Dockerfile (uv venv + agentscope install + optional
                node + ``extra_pip``).
            host_workdir (`str | None`, optional):
                Host directory bind-mounted to ``/workspace`` inside
                the container. ``None`` makes the workspace
                ephemeral — files written under ``/workspace`` live
                only in the container's writable layer and are lost
                on :meth:`close`. When set, the directory is created
                on demand and the ``sessions/`` layout is mirrored
                host-side.
            node_version (`str | None`, optional):
                Major Node.js version to bake into the image (e.g.
                ``"20"``). ``None`` skips Node entirely.
            extra_pip (`list[str] | None`, optional):
                Extra Python packages to install into the container's
                workspace venv at image-build time.
            env (`dict[str, str] | None`, optional):
                Environment variables to set inside the container.
            instructions (`str`, defaults to `_DEFAULT_INSTRUCTIONS`):
                System-prompt fragment template returned by
                :meth:`get_instructions`. Supports the ``{workdir}``
                placeholder, replaced with the container-side path.
        """
        super().__init__(workspace_id=workspace_id)

        # Backwards compatibility: accept legacy ``workdir`` kwarg.
        if "workdir" in kwargs:
            logger.warning(
                "DockerWorkspace parameter 'workdir' is deprecated, "
                "use 'host_workdir' instead.",
            )
            if host_workdir is None:
                host_workdir = kwargs.pop("workdir")

        # ── serializable config ─────────────────────────────────
        self.workdir = CONTAINER_WORKDIR
        self.base_image = base_image
        self.host_workdir = host_workdir
        self.node_version = node_version
        self.extra_pip: list[str] = list(extra_pip or [])
        self.env: dict[str, str] = dict(env or {})
        self.instructions = instructions.format(
            backend="Docker-based",
            workdir=self.workdir,
        )

        # ── runtime state ───────────────────────────────────────
        self._client: Any = None  # aiodocker.Docker
        self._container: Any = None
        self._image_tag: str = ""
        self._mcp_lock = asyncio.Lock()

    # ── lifecycle ───────────────────────────────────────────────

    async def initialize(self) -> None:
        """Build / reuse the image, start the container, and expose the backend.

        Steps:

        1. Build the workspace image (or reuse a tag-cache hit).
        2. Start the container with ``workdir`` (if any) bind-mounted.

        Idempotent — calling on an already-alive workspace is a no-op.

        Raises:
            RuntimeError: If the image build fails or the container
                fails to start.
        """
        if self.is_alive:
            return

        import aiodocker

        self._client = aiodocker.Docker()

        await self._build_or_reuse_image()

        await self._create_and_start_container()
        self._backend = DockerBackend(self._container, CONTAINER_WORKDIR)

        self.is_alive = True

    async def reset(self) -> None:
        """Return the workspace to an empty state.

        Wipes ``sessions/``, ``data/``, and ``projects/``.
        """
        async with self._mcp_lock:
            paths = [
                CONTAINER_SESSIONS_DIR,
                CONTAINER_DATA_DIR,
                f"{CONTAINER_WORKDIR}/projects",
            ]
            await self._exec(
                "rm -rf " + " ".join(shlex.quote(p) for p in paths),
            )

    async def close(self) -> None:
        """Stop and remove the container; release the aiodocker client.

        The cached image and the host ``workdir`` are intentionally
        left behind — a subsequent :meth:`initialize` reuses both.
        Errors during teardown are swallowed so
        that ``close`` is always safe to call (e.g. from
        ``__aexit__``).
        """
        if self._container is not None:
            # Linux native docker preserves container-side ownership on
            # bind-mounted host paths verbatim — files written by the
            # in-container root process land on host as root, so a
            # non-root host user (CI runner, IDE user) cannot remove
            # them. macOS Docker Desktop / Windows Docker remap uids
            # transparently, so this only matters on Linux. Best-effort:
            # exec failures are swallowed, and we still tear the
            # container down.
            if self.host_workdir is not None and sys.platform == "linux":
                try:
                    await self._exec(
                        f"chown -R {os.getuid()}:{os.getgid()} "
                        f"{shlex.quote(CONTAINER_WORKDIR)}",
                        timeout=10.0,
                    )
                except Exception:
                    pass
            try:
                await self._container.kill()
            except Exception:
                pass
            try:
                await self._container.delete(force=True)
            except Exception:
                pass
            self._container = None

        if self._client is not None:
            try:
                await self._client.close()
            except Exception:
                pass
            self._client = None

        self._backend = None
        self.is_alive = False

    # ── instructions ────────────────────────────────────────────

    async def get_instructions(self) -> str:
        """Return the system-prompt fragment for this workspace.

        The configured ``instructions`` template is formatted with the
        container-side ``{workdir}`` (i.e. ``/workspace``), since the
        agent always sees container-internal paths.
        """
        return self.instructions

    @property
    def _glob_helper_path(self) -> str | None:
        """Path of the standalone glob helper inside the container."""
        return f"{AGENTSCOPE_HOME}/_glob_helper.py"

    # ── tool / MCP / skill discovery ────────────────────────────

    async def list_tools(self) -> list[ToolBase]:
        """Built-in tools exposed by the workspace itself."""
        return await super().list_tools()

    # ── internals: image build ──────────────────────────────────

    async def _build_or_reuse_image(self) -> None:
        """Build the workspace image, or reuse a tag-cache hit.

        The tag is a content hash of the rendered Dockerfile plus
        every file copied into the build context. ``self._image_tag``
        is populated unconditionally so that the container-creation
        step has a stable reference, even on cache hits.

        Raises:
            RuntimeError: If a build error message comes through the
                docker stream.
        """
        ctx_dir, tag, _ = prepare_build_context(
            base_image=self.base_image,
            agentscope_home=AGENTSCOPE_HOME,
            container_workdir=CONTAINER_WORKDIR,
            node_version=self.node_version,
            extra_pip=self.extra_pip,
        )
        self._image_tag = tag

        try:
            try:
                await self._client.images.inspect(tag)
                logger.info("DockerWorkspace: image cache hit %r", tag)
                return
            except Exception:
                pass

            logger.info("DockerWorkspace: building image %r", tag)
            # The Docker daemon's POST /build endpoint requires the
            # build context as a tar archive in the request body.
            # docker-py hides this behind a ``path=`` shortcut that
            # tars the directory for you; aiodocker does *not* — we
            # have to tar ``ctx_dir`` ourselves and hand it over via
            # ``fileobj``.  ``arcname="."`` puts every entry at the
            # tar root so the daemon finds ``./Dockerfile`` (and the
            # ``COPY`` source files) without an extra prefix.
            tar_buf = io.BytesIO()
            with tarfile.open(fileobj=tar_buf, mode="w") as tf:
                tf.add(str(ctx_dir), arcname=".")
            tar_buf.seek(0)
            # ``encoding="identity"`` tells aiodocker the body is a
            # plain (uncompressed) tar — without it, aiodocker would
            # gzip our already-tarred bytes and the daemon would
            # reject the malformed stream.
            stream = self._client.images.build(
                fileobj=tar_buf,
                encoding="identity",
                tag=tag,
                stream=True,
                rm=True,
            )
            # Buffer recent stream lines so that a failing RUN step's
            # stderr is included in the RuntimeError below — the
            # daemon's ``error`` chunk only carries a one-line summary
            # ("command returned non-zero code: 1") and the actual
            # diagnostic is in the preceding ``stream`` chunks.
            tail: list[str] = []
            tail_max = 200
            async for chunk in stream:
                if isinstance(chunk, dict):
                    if "stream" in chunk:
                        msg = str(chunk["stream"]).rstrip()
                        if msg:
                            logger.debug("[docker build] %s", msg)
                            tail.append(msg)
                            if len(tail) > tail_max:
                                del tail[: len(tail) - tail_max]
                    if "error" in chunk:
                        log = "\n".join(tail)
                        raise RuntimeError(
                            f"docker build failed: {chunk['error']}\n"
                            f"--- last {len(tail)} build log lines ---\n"
                            f"{log}",
                        )
        finally:
            shutil.rmtree(ctx_dir, ignore_errors=True)

    # ── internals: container lifecycle ──────────────────────────

    async def _create_and_start_container(self) -> None:
        """Create + start the workspace container.

        Wires up:

        * ``Cmd: ["sleep", "infinity"]`` so the container stays up
          for backend exec calls.
        * Optional bind mount ``host workdir → /workspace``.
        * ``agentscope.workspace.id`` label for later discovery.
        """
        config: dict[str, Any] = {
            "Image": self._image_tag,
            "Cmd": ["sleep", "infinity"],
            "WorkingDir": CONTAINER_WORKDIR,
            "Labels": {
                "agentscope.workspace": "true",
                "agentscope.workspace.id": self.workspace_id,
            },
        }
        if self.env:
            config["Env"] = [f"{k}={v}" for k, v in self.env.items()]

        host_config: dict[str, Any] = {}
        if self.host_workdir is not None:
            os.makedirs(self.host_workdir, exist_ok=True)
            host_config["Binds"] = [
                f"{os.path.abspath(self.host_workdir)}:{CONTAINER_WORKDIR}:rw",
            ]
        config["HostConfig"] = host_config

        self._container = await self._client.containers.create_or_replace(
            name=f"as_ws_{self.workspace_id}",
            config=config,
        )
        await self._container.start()

        # Ensure the in-container shared dirs exist (also makes a newly
        # bind-mounted host workdir agentscope-shaped on first use).
        await self._exec(
            "mkdir -p "
            f"{shlex.quote(CONTAINER_DATA_DIR)} "
            f"{shlex.quote(CONTAINER_SESSIONS_DIR)}",
        )

    # ── internals: container I/O ────────────────────────────────

    async def _exec(
        self,
        command: str,
        *,
        timeout: float | None = None,
    ) -> _ExecResult:
        """Run ``sh -c <command>`` inside the container.

        The exec stream is consumed entirely so that ``stdout`` /
        ``stderr`` capture both stream channels in order.  The
        container's ``CONTAINER_WORKDIR`` is used as the working
        directory.

        Args:
            command: Shell command string. Caller is responsible for
                quoting via :func:`shlex.quote`.
            timeout: Maximum seconds to wait for completion.  ``None``
                waits indefinitely; on timeout an
                :class:`_ExecResult` with ``exit_code=-1`` and
                ``stderr=b"timed out"`` is returned (no exception).

        Returns:
            The captured exit code and IO streams.
        """

        async def _run() -> _ExecResult:
            exec_obj = await self._container.exec(
                cmd=["sh", "-c", command],
                workdir=CONTAINER_WORKDIR,
            )
            stdout: list[bytes] = []
            stderr: list[bytes] = []
            # ``exec_obj.start()`` returns aiodocker's ``Stream``
            # object — an async context manager wrapping a
            # persistent HTTP/1.1-Upgrade connection to the docker
            # daemon. Drain it with ``read_out()``: each call yields
            # a ``Message(stream=int, data=bytes)`` (channel 1 =
            # stdout, channel 2 = stderr), or ``None`` at EOF when
            # the exec process exits.  ``async with`` is required —
            # without it the underlying ``ClientResponse`` is leaked
            # and asyncio logs ``Unclosed response`` at GC time,
            # which on a closed event loop manifests as ``Event loop
            # is closed`` errors during pytest teardown.
            async with exec_obj.start() as stream:
                while True:
                    msg = await stream.read_out()
                    if msg is None:
                        break
                    if msg.stream == 1:
                        stdout.append(msg.data)
                    else:
                        stderr.append(msg.data)
            inspect = await exec_obj.inspect()
            code = inspect.get("ExitCode", -1)
            if code is None:
                code = -1
            return _ExecResult(
                exit_code=int(code),
                stdout=b"".join(stdout),
                stderr=b"".join(stderr),
            )

        if timeout is None:
            return await _run()
        try:
            return await asyncio.wait_for(_run(), timeout=timeout)
        except asyncio.TimeoutError:
            return _ExecResult(
                exit_code=-1,
                stdout=b"",
                stderr=b"timed out",
            )

    async def _read(self, path: str) -> bytes:
        """Fetch a file from the container as raw bytes.

        Uses ``get_archive`` (tarfile stream) and extracts the first
        regular member.  Compatible with the two stream shapes that
        aiodocker emits (sync ``dict`` payload or async chunk stream).

        Args:
            path: Absolute container-side path of the file to read.

        Returns:
            The file contents.

        Raises:
            FileNotFoundError: If the path does not exist in the
                container, or if the tar stream contains no regular
                file at that path.
        """

        from aiodocker import exceptions as aiodocker_exceptions

        try:
            # ``get_archive`` returns an already-parsed
            # :class:`tarfile.TarFile` (the daemon serves the file
            # entry as a tar stream, aiodocker drains it into memory
            # for us). Iterate members and return the first regular
            # file's bytes.
            tar = await self._container.get_archive(path)
        except aiodocker_exceptions.DockerError as exc:
            # The daemon answers with 404 + ``"Could not find the file
            # ... in container ..."`` when ``path`` is missing.
            # Translate that to ``FileNotFoundError`` so callers can
            # use the standard exception type instead of leaking the
            # aiodocker-specific class.
            if exc.status == 404:
                raise FileNotFoundError(
                    f"not found in container: {path}",
                ) from exc
            raise

        try:
            for member in tar.getmembers():
                if member.isfile():
                    f = tar.extractfile(member)
                    if f:
                        return f.read()
        finally:
            tar.close()
        raise FileNotFoundError(f"not found in container: {path}")

    async def _write(self, path: str, data: bytes) -> None:
        """Write raw bytes to a file inside the container.

        Creates the parent directory with ``mkdir -p`` first, then
        uploads a single-entry tar via ``put_archive``.  Overwrites
        an existing file at the same path.

        Args:
            path: Absolute container-side destination path.
            data: Raw file contents.
        """
        parent = posixpath.dirname(path) or "/"
        name = posixpath.basename(path)

        await self._exec(f"mkdir -p {shlex.quote(parent)}")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            # Preserve a sensible file mtime in the container instead of
            # leaving tar headers at the Unix epoch default.
            info.mtime = int(time.time())
            tf.addfile(info, io.BytesIO(data))
        await self._container.put_archive(parent, buf.getvalue())
