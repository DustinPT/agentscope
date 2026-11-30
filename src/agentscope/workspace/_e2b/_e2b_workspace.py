# -*- coding: utf-8 -*-
"""E2BWorkspace — sandboxed workspace backed by an E2B cloud sandbox."""
import asyncio
import json
import os
import shlex
import uuid
from dataclasses import dataclass
from typing import Any

from ..._logging import logger
from ...tool import ToolBase
from .._base import WorkspaceBase
from .._runtime_layout import runtime_agentscope_home_glob_helper_path
from .._utils import (
    DEFAULT_WORKSPACE_INSTRUCTIONS,
    _read_glob_helper_bytes,
)
from ._bootstrap import (
    AGENTSCOPE_HOME,
    DEFAULT_TEMPLATE,
    DEFAULT_TIMEOUT,
    METADATA_WORKSPACE_ID_KEY,
    SANDBOX_WORKDIR,
    bootstrap_commands,
    log_bootstrap_attempt,
)
from ._e2b_backend import E2BBackend



# ── small helpers ──────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _ExecResult:
    """Result of running a command inside the sandbox via ``commands.run``.

    Attributes:
        exit_code: Process exit code from the sandbox. ``-1`` indicates
            the SDK raised before producing a result (e.g. timeout or
            connection error captured in :attr:`stderr`).
        stdout: Captured stdout as raw bytes.
        stderr: Captured stderr as raw bytes.
    """

    exit_code: int
    stdout: bytes
    stderr: bytes

    def ok(self) -> bool:
        """Return ``True`` iff the command exited with code ``0``."""
        return self.exit_code == 0


# ── the workspace ──────────────────────────────────────────────────


class E2BWorkspace(WorkspaceBase):
    """Workspace backed by an E2B cloud sandbox.
    """

    def __init__(
        self,
        *,
        workspace_id: str | None = None,
        template: str = DEFAULT_TEMPLATE,
        api_key: str = "",
        domain: str = "",
        timeout_seconds: int = DEFAULT_TIMEOUT,
        env: dict[str, str] | None = None,
        sandbox_metadata: dict[str, str] | None = None,
        extra_pip: list[str] | None = None,
        instructions: str = DEFAULT_WORKSPACE_INSTRUCTIONS,
    ) -> None:
        """Construct an :class:`E2BWorkspace`.

        The sandbox is *not* started here; call :meth:`initialize`
        (or use the workspace as an ``async`` context manager).

        Args:
            workspace_id (`str | None`, optional):
                Stable identifier; doubles as the value stored in the
                sandbox's ``agentscope.workspace.id`` metadata for
                later reattachment. ``None`` generates a fresh UUID.
            template (`str`, defaults to `DEFAULT_TEMPLATE`):
                E2B template id. Defaults to ``"base"`` — the stock
                Ubuntu image with python3 + curl, which is enough for
                the bootstrap to install uv on top.
            api_key (`str`, defaults to `""`):
                E2B API key. ``""`` falls back to the ``E2B_API_KEY``
                env var.
            domain (`str`, defaults to `""`):
                Optional custom E2B domain (self-hosted etc.).
            timeout_seconds (`int`, defaults to `DEFAULT_TIMEOUT`):
                Sandbox keep-alive timeout passed to ``create`` /
                ``connect``.
            env (`dict[str, str] | None`, optional):
                Environment variables baked into the sandbox at
                create time (``envs`` parameter on the SDK side).
            sandbox_metadata (`dict[str, str] | None`, optional):
                Extra metadata merged with
                ``{METADATA_WORKSPACE_ID_KEY: workspace_id}``. Useful
                for attaching ``user_id`` / ``agent_id`` for E2B
                dashboard filtering.
            extra_pip (`list[str] | None`, optional):
                Reserved for compatibility with older configs.
            instructions (`str`, defaults to `_DEFAULT_INSTRUCTIONS`):
                System-prompt fragment template returned by
                :meth:`get_instructions`.
        """
        super().__init__(workspace_id=workspace_id)

        # ── serializable config ─────────────────────────────────
        self.workdir = SANDBOX_WORKDIR
        self.template = template
        self.api_key = api_key
        self.domain = domain
        self.timeout_seconds = timeout_seconds
        self.env: dict[str, str] = dict(env or {})
        self.sandbox_metadata: dict[str, str] = dict(sandbox_metadata or {})
        self.extra_pip: list[str] = list(extra_pip or [])
        self.instructions = instructions.format(
            backend="E2B-based",
            workdir=self.workdir,
        )

        # ── runtime state ───────────────────────────────────────
        self._sandbox: Any = None  # e2b.AsyncSandbox
        self._mcp_lock = asyncio.Lock()

    # ── lifecycle ───────────────────────────────────────────────

    @property
    def sandbox_id(self) -> str | None:
        """E2B sandbox id, or ``None`` if not started."""
        return self._sandbox.sandbox_id if self._sandbox else None

    async def initialize(self) -> None:
        """Reattach or create the sandbox, then expose the backend.

        Steps:

        1. Look up an existing sandbox via
           ``AsyncSandbox.list(query=SandboxQuery(metadata=...))``.
           If found, ``AsyncSandbox.connect(sandbox_id=...)`` reattaches
           — it auto-resumes paused sandboxes.
        2. If not found, ``AsyncSandbox.create(...)`` provisions a
           fresh sandbox tagged with our metadata and runs bootstrap.
        3. If bootstrap output is missing on a reattached sandbox
           (e.g. a previous bootstrap was interrupted), run bootstrap again.

        Idempotent — a no-op when already alive.
        """
        if self.is_alive:
            return

        await self._attach_or_create_sandbox()
        self._backend = E2BBackend(self._sandbox, SANDBOX_WORKDIR)

        helper_path = self._glob_helper_path
        if helper_path is not None and not await self._sandbox.files.exists(helper_path):
            # ``_exec`` pins ``cwd=SANDBOX_WORKDIR`` so the very first
            # bootstrap command (which itself is ``mkdir -p``) would
            # fail before it ran when the dir does not yet exist.
            # Create it directly via the SDK with no cwd to break the
            # chicken-and-egg.
            await self._sandbox.commands.run(
                f"mkdir -p {shlex.quote(SANDBOX_WORKDIR)}",
            )
            await self._run_bootstrap()

        await self._ensure_workspace_dirs()
        self.is_alive = True

    async def reset(self) -> None:
        """Return the workspace to an empty state.

        Wipes the shared workspace directories.
        """
        async with self._mcp_lock:
            await self._reset_workspace_dirs()

    async def close(self) -> None:
        """Pause the sandbox and release host-side resources.

        ``sandbox.pause()`` (not ``kill()``) keeps the sandbox's
        filesystem so the next :meth:`initialize` can reattach to it
        via metadata lookup.

        Errors during teardown are swallowed so ``close`` is always
        safe to call (e.g. from ``__aexit__``).
        """
        if self._sandbox is not None:
            try:
                await self._sandbox.pause()
            except Exception as e:
                logger.warning("E2BWorkspace: pause failed: %s", e)
            self._sandbox = None

        self._backend = None
        self.is_alive = False

    # ── instructions ────────────────────────────────────────────

    async def get_instructions(self) -> str:
        """Return the system-prompt fragment for this workspace.

        Substitutes ``{workdir}`` in the configured template with
        the sandbox-side path (``/home/user/workspace``). The agent
        always sees sandbox-internal paths.
        """
        return self.instructions

    @property
    def _glob_helper_path(self) -> str | None:
        """Path of the standalone glob helper inside the sandbox."""
        return runtime_agentscope_home_glob_helper_path(
            self.get_backend(),
            AGENTSCOPE_HOME,
        )

    # ── tool / MCP / skill discovery ────────────────────────────

    async def list_tools(self) -> list[ToolBase]:
        """Built-in tools exposed by the workspace itself."""
        return await super().list_tools()

    # ── offload ─────────────────────────────────────────────────

    # ── internals: sandbox attach / create ─────────────────────

    async def _attach_or_create_sandbox(self) -> None:
        """Reattach to an existing sandbox by metadata, or create one.

        Resolution rule: a single sandbox is expected per
        ``workspace_id``. If multiple are returned (e.g. a leaked
        running + paused pair after an unclean shutdown) we attach to
        the newest by ``started_at`` and log a warning — manual
        cleanup is left to the operator.

        Always blocks until the sandbox's envd answers
        :meth:`AsyncSandbox.is_running` so the caller can issue
        ``commands`` / ``files`` calls without hitting transient
        "not yet routable" errors — typical on a paused sandbox that
        has just been auto-resumed via ``connect``.
        """
        from e2b import AsyncSandbox

        existing = await self._find_existing_sandbox()

        api_opts = self._api_opts()
        if existing is not None:
            self._sandbox = await AsyncSandbox.connect(
                sandbox_id=existing.sandbox_id,
                timeout=self.timeout_seconds,
                **api_opts,
            )
        else:
            merged_metadata = {
                METADATA_WORKSPACE_ID_KEY: self.workspace_id,
                **self.sandbox_metadata,
            }
            create_kwargs: dict[str, Any] = {
                "template": self.template,
                "timeout": self.timeout_seconds,
                "metadata": merged_metadata,
                **api_opts,
            }
            if self.env:
                create_kwargs["envs"] = self.env

            self._sandbox = await AsyncSandbox.create(**create_kwargs)

        await self._wait_until_running()

    async def _wait_until_running(self, timeout: float = 30.0) -> None:
        """Poll ``self._sandbox.is_running()`` until it answers ``True``.

        ``AsyncSandbox.create`` / ``AsyncSandbox.connect`` can return
        before the in-sandbox envd is routable. Subsequent
        ``commands.run`` / ``files.exists`` calls against an
        unrouted envd surface as transient SDK errors. We poll envd's
        own ``/health`` (which is what :meth:`AsyncSandbox.is_running`
        wraps — 502 → ``False``, 200 → ``True``) until it goes green.

        Args:
            timeout (`float`, defaults to `30.0`):
                Hard ceiling in seconds. Raises :class:`RuntimeError`
                if envd is still not routable after this long.
        """
        deadline = asyncio.get_event_loop().time() + timeout
        delay = 0.1
        while asyncio.get_event_loop().time() < deadline:
            try:
                if await self._sandbox.is_running():
                    return
            except Exception as e:  # noqa: BLE001
                # SDK can raise on transient network / proxy errors
                # while the sandbox is still provisioning. Treat as
                # "not yet" and keep polling.
                logger.debug(
                    "E2BWorkspace: is_running probe error (will retry): %s",
                    e,
                )
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, 1.0)
        raise RuntimeError(
            f"E2B sandbox did not become ready within {timeout}s "
            f"(workspace_id={self.workspace_id!r})",
        )

    async def _find_existing_sandbox(self) -> Any:
        """List sandboxes filtered by ``workspace_id`` metadata.

        Returns the most recent :class:`SandboxInfo` (paused or
        running) or ``None`` if no match exists.
        """
        from e2b import AsyncSandbox
        from e2b.api.client.models.sandbox_state import SandboxState
        from e2b.sandbox.sandbox_api import SandboxQuery

        query = SandboxQuery(
            metadata={METADATA_WORKSPACE_ID_KEY: self.workspace_id},
            state=[SandboxState.PAUSED, SandboxState.RUNNING],
        )

        candidates: list[Any] = []
        paginator = AsyncSandbox.list(query=query, **self._api_opts())
        while paginator.has_next:
            try:
                page = await paginator.next_items()
            except Exception as e:
                logger.warning(
                    "E2BWorkspace: list sandboxes failed: %s",
                    e,
                )
                break
            candidates.extend(page)

        if not candidates:
            return None
        if len(candidates) > 1:
            logger.warning(
                "E2BWorkspace: %d sandboxes match workspace_id=%r; "
                "attaching to most recent",
                len(candidates),
                self.workspace_id,
            )
        candidates.sort(key=lambda s: s.started_at, reverse=True)
        return candidates[0]

    def _api_opts(self) -> dict[str, Any]:
        """Common ``api_key`` / ``domain`` opts forwarded to E2B SDK calls."""
        opts: dict[str, Any] = {}
        if self.api_key:
            opts["api_key"] = self.api_key
        if self.domain:
            opts["domain"] = self.domain
        return opts

    # ── internals: bootstrap ────────────────────────────────────

    async def _run_bootstrap(self) -> None:
        """Provision a fresh sandbox with shared tooling."""
        log_bootstrap_attempt(self.workspace_id)
        commands = bootstrap_commands()
        for cmd in commands:
            r = await self._exec(cmd, timeout=600.0)
            if not r.ok():
                raise RuntimeError(
                    f"E2BWorkspace bootstrap failed (exit {r.exit_code}) "
                    f"for: {cmd!r}\n"
                    f"stderr: {r.stderr.decode(errors='replace')}\n"
                    f"stdout: {r.stdout.decode(errors='replace')}",
                )

        await self._exec(f"mkdir -p {AGENTSCOPE_HOME}/.runtime/helpers")
        await self._sandbox.files.write(
            f"{AGENTSCOPE_HOME}/.runtime/helpers/_glob_helper.py",
            _read_glob_helper_bytes(),
        )

    async def _seed_skills(self) -> None:
        """Legacy helper kept for compatibility; seeding is agent-scoped."""
        return

    # ── internals: sandbox I/O ──────────────────────────────────

    async def _exec(
        self,
        command: str,
        *,
        timeout: float | None = None,
    ) -> _ExecResult:
        """Run ``sh -c <command>`` inside the sandbox via the SDK.

        ``commands.run`` raises :class:`CommandExitException` on
        non-zero exit by default; we catch it and translate into the
        same :class:`_ExecResult` shape Docker uses, so callers can do
        ``if not r.ok(): ...`` consistently. Other SDK errors also
        come back as a non-zero ``_ExecResult`` rather than bubbling up
        — long-running ``mkdir -p`` and ``find`` calls should never
        crash the workspace.
        """
        from e2b import CommandExitException

        kwargs: dict[str, Any] = {"cwd": SANDBOX_WORKDIR}
        if timeout is not None:
            kwargs["timeout"] = timeout
        try:
            res = await self._sandbox.commands.run(command, **kwargs)
            return _ExecResult(
                exit_code=int(res.exit_code or 0),
                stdout=(res.stdout or "").encode("utf-8"),
                stderr=(res.stderr or "").encode("utf-8"),
            )
        except CommandExitException as e:
            return _ExecResult(
                exit_code=int(e.exit_code or 1),
                stdout=(e.stdout or "").encode("utf-8"),
                stderr=(e.stderr or "").encode("utf-8"),
            )
        except Exception as e:  # noqa: BLE001
            return _ExecResult(
                exit_code=-1,
                stdout=b"",
                stderr=str(e).encode("utf-8"),
            )

    async def _read(self, path: str) -> bytes:
        """Read a file from the sandbox.

        Translates the SDK's ``FileNotFoundException`` into the stdlib
        ``FileNotFoundError`` so callers can use the standard
        exception type (matching :meth:`DockerWorkspace._read`).
        """
        from e2b import FileNotFoundException

        try:
            data = await self._sandbox.files.read(path, format="bytes")
        except FileNotFoundException as exc:
            raise FileNotFoundError(
                f"not found in sandbox: {path}",
            ) from exc
        return bytes(data)
