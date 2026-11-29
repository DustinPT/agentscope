# -*- coding: utf-8 -*-
"""Backend abstraction for builtin tools."""

from __future__ import annotations

import asyncio
import os
import posixpath
import shlex
import signal
import shutil
import tempfile
from abc import ABC, abstractmethod
from dataclasses import dataclass
from types import ModuleType
from typing import Any, AsyncIterator

import aiofiles

DEFAULT_READ_CHUNK_SIZE = 1024 * 1024
_FIND_ENTRY_FORMAT = "%Y\\t%s\\t%T@\\t%f\\0"


@dataclass(frozen=True, slots=True)
class ExecResult:
    """Result of running a shell command via a backend."""

    exit_code: int
    stdout: bytes
    stderr: bytes

    def ok(self) -> bool:
        """Whether the command exited successfully."""
        return self.exit_code == 0


@dataclass(frozen=True, slots=True)
class DirEntry:
    """One entry from :meth:`BackendBase.scandir`."""

    name: str
    is_dir: bool
    size_bytes: int | None = None
    mtime: float | None = None


@dataclass(frozen=True, slots=True)
class ShellSnapshot:
    """Best-effort snapshot of one running shell command."""

    exit_code: int | None
    stdout: bytes
    stderr: bytes


class ShellHandle(ABC):
    """Lifecycle handle for one started shell command."""

    @abstractmethod
    def snapshot(self) -> ShellSnapshot:
        """Return the latest buffered stdout/stderr snapshot."""

    @abstractmethod
    async def wait(
        self,
        timeout: float | None = None,
    ) -> ExecResult | None:
        """Wait for completion, or return ``None`` on timeout."""

    @abstractmethod
    async def terminate(self) -> None:
        """Stop the command and release its resources."""


def _normalize_newlines(text: str) -> str:
    """Normalize Windows and classic-Mac newlines to ``\\n``."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


class BackendBase(ABC):
    """Filesystem and subprocess interface for tools and workspace sync."""

    _path_module: ModuleType = posixpath

    def __init__(self, *, ready: bool = True) -> None:
        self._ready_event = asyncio.Event()
        self._ready = ready
        self._init_error: str | None = None
        if ready:
            self._ready_event.set()

    async def initialize(self) -> None:
        """Initialize backend runtime state before tool execution."""
        self._mark_ready()

    async def close(self) -> None:
        """Release backend runtime state."""
        self._mark_closed()

    async def wait_until_ready(self) -> None:
        """Block until backend initialization completes or fails."""
        await self._ready_event.wait()
        if self._ready:
            return
        raise RuntimeError(
            self._init_error
            or f"{type(self).__name__} is not ready for tool execution.",
        )

    def _mark_initializing(self) -> None:
        self._ready = False
        self._init_error = None
        self._ready_event.clear()

    def _mark_ready(self) -> None:
        self._ready = True
        self._init_error = None
        self._ready_event.set()

    def _mark_failed(self, exc: Exception) -> None:
        self._ready = False
        self._init_error = str(exc)
        self._ready_event.set()

    def _mark_closed(self) -> None:
        self._ready = False
        self._init_error = f"{type(self).__name__} is closed."
        self._ready_event.set()

    def join_path(self, path: str, *paths: str) -> str:
        return self._path_module.join(path, *paths)

    def dirname(self, path: str) -> str:
        return self._path_module.dirname(path)

    def basename(self, path: str) -> str:
        return self._path_module.basename(path)

    def isabs(self, path: str) -> bool:
        return self._path_module.isabs(path)

    def normpath(self, path: str) -> str:
        return self._path_module.normpath(path)

    def abspath(self, path: str, *, cwd: str) -> str:
        if self._path_module.isabs(path):
            return self._path_module.normpath(path)
        return self._path_module.normpath(self._path_module.join(cwd, path))

    @abstractmethod
    async def exec_shell(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecResult:
        """Run a program directly from an argument vector."""

    @abstractmethod
    async def start_shell(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> ShellHandle:
        """Start a program and return a handle for later observation."""

    @abstractmethod
    async def read_file(self, path: str) -> bytes:
        """Read the full contents of ``path`` as raw bytes."""

    @abstractmethod
    async def write_file(self, path: str, data: bytes) -> None:
        """Write ``data`` to ``path``, creating parent directories."""

    @abstractmethod
    async def ensure_dir(self, path: str) -> None:
        """Create ``path`` as a directory if it does not already exist."""

    async def upload_directory(self, local_dir: str, dest_dir: str) -> None:
        """Copy one host-local directory into the backend filesystem."""
        if not os.path.isdir(local_dir):
            raise FileNotFoundError(f"local directory not found: {local_dir}")

        await self.ensure_dir(dest_dir)
        for root, dirs, files in os.walk(local_dir):
            dirs.sort()
            files.sort()
            rel_root = os.path.relpath(root, local_dir)
            current_dest = dest_dir
            if rel_root != ".":
                current_dest = self.join_path(
                    dest_dir,
                    *rel_root.split(os.sep),
                )
                await self.ensure_dir(current_dest)

            for dir_name in dirs:
                await self.ensure_dir(self.join_path(current_dest, dir_name))

            for file_name in files:
                local_path = os.path.join(root, file_name)
                remote_path = self.join_path(current_dest, file_name)
                async with aiofiles.open(local_path, mode="rb") as file_obj:
                    await self.write_file(remote_path, await file_obj.read())

    async def write_stream(
        self,
        path: str,
        stream: AsyncIterator[bytes],
    ) -> None:
        chunks = [chunk async for chunk in stream]
        await self.write_file(path, b"".join(chunks))

    async def read_stream(
        self,
        path: str,
        chunk_size: int = DEFAULT_READ_CHUNK_SIZE,
    ) -> AsyncIterator[bytes]:
        data = await self.read_file(path)
        for start in range(0, len(data), chunk_size):
            yield data[start : start + chunk_size]

    async def getcwd(self) -> str:
        result = await self.exec_shell(["pwd"])
        return result.stdout.decode("utf-8", errors="replace").strip()

    async def expanduser(self, path: str) -> str:
        if not path or path[0] != "~":
            return path
        if len(path) > 1 and path[1] not in ("/", self._path_module.sep):
            return path
        result = await self.exec_shell(["printenv", "HOME"])
        home = result.stdout.decode("utf-8", errors="replace").strip()
        if not home:
            return path
        return home + path[1:]

    async def file_exists(self, path: str) -> bool:
        return (await self.exec_shell(["test", "-e", path])).ok()

    async def is_dir(self, path: str) -> bool:
        return (await self.exec_shell(["test", "-d", path])).ok()

    async def list_dir(
        self,
        path: str,
        *,
        recursive: bool = False,
    ) -> list[str]:
        if recursive:
            command = ["find", path, "-type", "f", "-print0"]
        else:
            command = [
                "find",
                path,
                "-mindepth",
                "1",
                "-maxdepth",
                "1",
                "-printf",
                "%f\\0",
            ]
        result = await self.exec_shell(command)
        if not result.ok():
            return []
        return [
            part.decode("utf-8", errors="surrogateescape")
            for part in result.stdout.split(b"\0")
            if part
        ]

    async def scandir(self, path: str) -> list[DirEntry]:
        return await self._find_entries(
            [
                "find",
                path,
                "-mindepth",
                "1",
                "-maxdepth",
                "1",
                "-printf",
                _FIND_ENTRY_FORMAT,
            ],
        )

    async def stat(self, path: str) -> DirEntry | None:
        entries = await self._find_entries(
            ["find", path, "-maxdepth", "0", "-printf", _FIND_ENTRY_FORMAT],
            skip_unresolvable=True,
        )
        return entries[0] if entries else None

    async def _find_entries(
        self,
        command: list[str],
        *,
        skip_unresolvable: bool = False,
    ) -> list[DirEntry]:
        result = await self.exec_shell(command)
        if not result.ok():
            return []

        entries: list[DirEntry] = []
        for record in result.stdout.split(b"\0"):
            if not record:
                continue
            fields = record.decode("utf-8", errors="surrogateescape").split(
                "\t",
                3,
            )
            if len(fields) != 4:
                continue
            kind, raw_size, raw_mtime, name = fields
            try:
                size: int | None = int(raw_size)
            except ValueError:
                size = None
            try:
                mtime: float | None = float(raw_mtime)
            except ValueError:
                mtime = None
            if kind in ("N", "L", "?"):
                if skip_unresolvable:
                    continue
                size, mtime = None, None
            is_dir = kind == "d"
            entries.append(
                DirEntry(
                    name=name,
                    is_dir=is_dir,
                    size_bytes=None if is_dir else size,
                    mtime=mtime,
                ),
            )
        return entries

    async def stat_mtime(self, path: str) -> float | None:
        quoted = shlex.quote(path)
        script = (
            f"stat -c %Y {quoted} 2>/dev/null || "
            f"stat -f %m {quoted} 2>/dev/null"
        )
        result = await self.exec_shell(["sh", "-c", script])
        if not result.ok():
            return None
        try:
            return float(
                result.stdout.decode("utf-8", errors="replace").strip(),
            )
        except ValueError:
            return None

    async def delete_path(self, path: str) -> None:
        await self.exec_shell(["rm", "-rf", path])


def _subprocess_creation_kwargs() -> dict[str, Any]:
    """Return platform-specific subprocess creation options."""
    if os.name != "nt":
        return {}

    import subprocess

    return {
        "creationflags": getattr(
            subprocess,
            "CREATE_NO_WINDOW",
            0x08000000,
        ),
    }


class LocalBackend(BackendBase):
    """Host-local backend implementation."""

    _path_module = os.path

    def __init__(self) -> None:
        super().__init__(ready=True)

    class _LocalShellHandle(ShellHandle):
        """Buffered subprocess handle for host-local shell execution."""

        def __init__(
            self,
            process: asyncio.subprocess.Process,
            stdout_task: asyncio.Task[None],
            stderr_task: asyncio.Task[None],
            stdout_buffer: bytearray,
            stderr_buffer: bytearray,
        ) -> None:
            self._process = process
            self._stdout_task = stdout_task
            self._stderr_task = stderr_task
            self._stdout_buffer = stdout_buffer
            self._stderr_buffer = stderr_buffer

        def snapshot(self) -> ShellSnapshot:
            return ShellSnapshot(
                exit_code=self._process.returncode,
                stdout=bytes(self._stdout_buffer),
                stderr=bytes(self._stderr_buffer),
            )

        async def wait(
            self,
            timeout: float | None = None,
        ) -> ExecResult | None:
            try:
                if timeout is None:
                    await self._process.wait()
                else:
                    await asyncio.wait_for(self._process.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                return None

            await asyncio.gather(
                self._stdout_task,
                self._stderr_task,
                return_exceptions=True,
            )
            snapshot = self.snapshot()
            return ExecResult(
                exit_code=snapshot.exit_code or 0,
                stdout=snapshot.stdout,
                stderr=snapshot.stderr,
            )

        async def terminate(self) -> None:
            if self._process.returncode is None:
                if os.name != "nt":
                    try:
                        os.killpg(
                            os.getpgid(self._process.pid),
                            signal.SIGTERM,
                        )
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(
                            self._process.wait(),
                            timeout=1.0,
                        )
                    except asyncio.TimeoutError:
                        try:
                            os.killpg(
                                os.getpgid(self._process.pid),
                                signal.SIGKILL,
                            )
                        except ProcessLookupError:
                            pass
                        await self._process.wait()
                else:
                    self._process.kill()
                    await self._process.wait()
            await asyncio.gather(
                self._stdout_task,
                self._stderr_task,
                return_exceptions=True,
            )

    @staticmethod
    async def _read_pipe(
        stream: asyncio.StreamReader | None,
        buffer: bytearray,
    ) -> None:
        if stream is None:
            return
        while True:
            chunk = await stream.read(DEFAULT_READ_CHUNK_SIZE)
            if not chunk:
                return
            buffer.extend(chunk)

    async def exec_shell(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecResult:
        try:
            handle = await self.start_shell(
                command,
                cwd=cwd,
                env=env,
            )
        except (FileNotFoundError, NotADirectoryError, OSError) as exc:
            return ExecResult(
                exit_code=127,
                stdout=b"",
                stderr=str(exc).encode("utf-8"),
            )

        result = await handle.wait(timeout=timeout)
        if result is not None:
            return result

        await handle.terminate()
        return ExecResult(exit_code=-1, stdout=b"", stderr=b"timed out")

    async def start_shell(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> ShellHandle:
        kwargs = _subprocess_creation_kwargs()
        if cwd is not None:
            kwargs["cwd"] = cwd
        if env:
            kwargs["env"] = {**os.environ, **env}
        if os.name != "nt":
            kwargs["start_new_session"] = True

        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **kwargs,
        )
        stdout_buffer = bytearray()
        stderr_buffer = bytearray()
        stdout_task = asyncio.create_task(
            self._read_pipe(process.stdout, stdout_buffer),
        )
        stderr_task = asyncio.create_task(
            self._read_pipe(process.stderr, stderr_buffer),
        )
        return self._LocalShellHandle(
            process=process,
            stdout_task=stdout_task,
            stderr_task=stderr_task,
            stdout_buffer=stdout_buffer,
            stderr_buffer=stderr_buffer,
        )

    async def read_file(self, path: str) -> bytes:
        async with aiofiles.open(path, mode="rb") as f:
            return await f.read()

    async def write_file(self, path: str, data: bytes) -> None:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        async with aiofiles.open(path, mode="wb") as f:
            await f.write(data)

    async def ensure_dir(self, path: str) -> None:
        os.makedirs(path, exist_ok=True)

    async def upload_directory(self, local_dir: str, dest_dir: str) -> None:
        """Copy one local directory with ``copytree``."""
        if not os.path.isdir(local_dir):
            raise FileNotFoundError(f"local directory not found: {local_dir}")
        parent = os.path.dirname(dest_dir)
        if parent:
            os.makedirs(parent, exist_ok=True)

        import shutil

        await asyncio.to_thread(
            shutil.copytree,
            local_dir,
            dest_dir,
            dirs_exist_ok=False,
        )

    async def write_stream(
        self,
        path: str,
        stream: AsyncIterator[bytes],
    ) -> None:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        async with aiofiles.open(path, mode="wb") as f:
            async for chunk in stream:
                await f.write(chunk)

    async def read_stream(
        self,
        path: str,
        chunk_size: int = DEFAULT_READ_CHUNK_SIZE,
    ) -> AsyncIterator[bytes]:
        async with aiofiles.open(path, mode="rb") as f:
            while chunk := await f.read(chunk_size):
                yield chunk

    async def getcwd(self) -> str:
        return os.getcwd()

    async def expanduser(self, path: str) -> str:
        return os.path.expanduser(path)

    async def file_exists(self, path: str) -> bool:
        return os.path.exists(path)

    async def is_dir(self, path: str) -> bool:
        return os.path.isdir(path)

    async def list_dir(
        self,
        path: str,
        *,
        recursive: bool = False,
    ) -> list[str]:
        if recursive:
            results: list[str] = []
            for root, _dirs, files in os.walk(path):
                for file in files:
                    results.append(os.path.join(root, file))
            return results
        return os.listdir(path)

    async def scandir(self, path: str) -> list[DirEntry]:
        entries: list[DirEntry] = []
        with os.scandir(path) as it:
            for entry in it:
                try:
                    stat_result = entry.stat(follow_symlinks=True)
                    is_dir = entry.is_dir(follow_symlinks=True)
                    entries.append(
                        DirEntry(
                            name=entry.name,
                            is_dir=is_dir,
                            size_bytes=None if is_dir else stat_result.st_size,
                            mtime=stat_result.st_mtime,
                        ),
                    )
                except FileNotFoundError:
                    entries.append(
                        DirEntry(
                            name=entry.name,
                            is_dir=False,
                            size_bytes=None,
                            mtime=None,
                        ),
                    )
        return entries

    async def stat(self, path: str) -> DirEntry | None:
        if not os.path.exists(path):
            return None
        stat_result = os.stat(path)
        is_dir = os.path.isdir(path)
        return DirEntry(
            name=os.path.basename(path),
            is_dir=is_dir,
            size_bytes=None if is_dir else stat_result.st_size,
            mtime=stat_result.st_mtime,
        )

    async def stat_mtime(self, path: str) -> float | None:
        try:
            return os.path.getmtime(path)
        except OSError:
            return None

    async def delete_path(self, path: str) -> None:
        import shutil

        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass


class SSHBackend(BackendBase):
    """SSH-backed backend implementation for remote Linux workspaces."""

    _path_module = posixpath

    class _SSHShellHandle(ShellHandle):
        """Buffered subprocess handle for SSH shell execution."""

        def __init__(
            self,
            process: asyncio.subprocess.Process,
            stdout_task: asyncio.Task[None],
            stderr_task: asyncio.Task[None],
            stdout_buffer: bytearray,
            stderr_buffer: bytearray,
        ) -> None:
            self._process = process
            self._stdout_task = stdout_task
            self._stderr_task = stderr_task
            self._stdout_buffer = stdout_buffer
            self._stderr_buffer = stderr_buffer

        def snapshot(self) -> ShellSnapshot:
            return ShellSnapshot(
                exit_code=self._process.returncode,
                stdout=bytes(self._stdout_buffer),
                stderr=bytes(self._stderr_buffer),
            )

        async def wait(
            self,
            timeout: float | None = None,
        ) -> ExecResult | None:
            try:
                if timeout is None:
                    await self._process.wait()
                else:
                    await asyncio.wait_for(self._process.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                return None

            await asyncio.gather(
                self._stdout_task,
                self._stderr_task,
                return_exceptions=True,
            )
            snapshot = self.snapshot()
            return ExecResult(
                exit_code=snapshot.exit_code or 0,
                stdout=snapshot.stdout,
                stderr=snapshot.stderr,
            )

        async def terminate(self) -> None:
            await _terminate_process(self._process)
            await asyncio.gather(
                self._stdout_task,
                self._stderr_task,
                return_exceptions=True,
            )

    def __init__(
        self,
        *,
        ssh_target: str,
        remote_root: str,
        ssh_port: int | None = None,
        ssh_config_path: str | None = None,
        ssh_options: list[str] | None = None,
    ) -> None:
        super().__init__(ready=False)
        self.ssh_target = ssh_target
        self.remote_root = remote_root.strip()
        self.ssh_port = ssh_port
        self.ssh_config_path = ssh_config_path
        self.ssh_options = list(ssh_options or [])

    async def initialize(self) -> None:
        """Validate SSH executables and ensure the remote workspace layout."""
        self._mark_initializing()
        try:
            if not self.remote_root:
                raise ValueError(
                    "SSH backend remote_root is empty. "
                    "Check the workspace basedir configuration.",
                )
            if shutil.which("ssh") is None:
                raise FileNotFoundError(
                    "SSH executable 'ssh' not found in PATH.",
                )
            if shutil.which("scp") is None:
                raise FileNotFoundError(
                    "SCP executable 'scp' not found in PATH.",
                )

            for path in (
                self.remote_root,
                self.join_path(self.remote_root, "sessions"),
                self.join_path(self.remote_root, "projects"),
            ):
                command = self._ssh_exec_command(["mkdir", "-p", path])
                result = await self._run_local_command(command)
                if not result.ok():
                    stderr = result.stderr.decode("utf-8", errors="replace").strip()
                    stdout = result.stdout.decode("utf-8", errors="replace").strip()
                    raise OSError(
                        "Failed to create remote SSH workspace directory "
                        f"{path!r} on target {self.ssh_target!r}. "
                        f"command={command!r}. "
                        f"stderr={stderr!r}. stdout={stdout!r}.",
                    )
        except Exception as exc:
            self._mark_failed(exc)
            raise
        self._mark_ready()

    async def close(self) -> None:
        """Mark the backend unavailable."""
        self._mark_closed()

    def _ssh_base_command(self) -> list[str]:
        command = ["ssh"]
        if self.ssh_config_path:
            command.extend(["-F", self.ssh_config_path])
        if self.ssh_port is not None:
            command.extend(["-p", str(self.ssh_port)])
        for option in self.ssh_options:
            command.extend(["-o", option])
        command.append(self.ssh_target)
        return command

    def _scp_base_command(self) -> list[str]:
        command = ["scp"]
        if self.ssh_config_path:
            command.extend(["-F", self.ssh_config_path])
        if self.ssh_port is not None:
            command.extend(["-P", str(self.ssh_port)])
        for option in self.ssh_options:
            command.extend(["-o", option])
        return command

    def _build_remote_script(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        fragments: list[str] = []
        if cwd is not None:
            fragments.append(f"cd {shlex.quote(cwd)}")
        if env:
            for key, value in env.items():
                fragments.append(f"export {key}={shlex.quote(value)}")
        fragments.append(shlex.join(command))
        return " && ".join(fragments)

    def _ssh_exec_command(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> list[str]:
        script = self._build_remote_script(command, cwd=cwd, env=env)
        remote_command = f"bash -lc {shlex.quote(script)}"
        return [*self._ssh_base_command(), remote_command]

    async def _run_local_command(
        self,
        command: list[str],
        *,
        input_data: bytes | None = None,
        timeout: float | None = None,
    ) -> ExecResult:
        kwargs = _subprocess_creation_kwargs()
        if os.name != "nt":
            kwargs["start_new_session"] = True

        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE if input_data is not None else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **kwargs,
            )
        except (FileNotFoundError, NotADirectoryError, OSError) as exc:
            return ExecResult(
                exit_code=127,
                stdout=b"",
                stderr=str(exc).encode("utf-8"),
            )

        try:
            if timeout is None:
                stdout, stderr = await process.communicate(input_data)
            else:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(input_data),
                    timeout=timeout,
                )
        except asyncio.TimeoutError:
            await _terminate_process(process)
            return ExecResult(exit_code=-1, stdout=b"", stderr=b"timed out")

        return ExecResult(
            exit_code=process.returncode or 0,
            stdout=stdout or b"",
            stderr=stderr or b"",
        )

    @staticmethod
    def _remote_spec(ssh_target: str, path: str) -> str:
        return f"{ssh_target}:{path}"

    async def exec_shell(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecResult:
        await self.wait_until_ready()
        return await self._run_local_command(
            self._ssh_exec_command(command, cwd=cwd, env=env),
            timeout=timeout,
        )

    async def start_shell(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> ShellHandle:
        await self.wait_until_ready()
        kwargs = _subprocess_creation_kwargs()
        if os.name != "nt":
            kwargs["start_new_session"] = True

        process = await asyncio.create_subprocess_exec(
            *self._ssh_exec_command(command, cwd=cwd, env=env),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **kwargs,
        )
        stdout_buffer = bytearray()
        stderr_buffer = bytearray()
        stdout_task = asyncio.create_task(
            LocalBackend._read_pipe(process.stdout, stdout_buffer),
        )
        stderr_task = asyncio.create_task(
            LocalBackend._read_pipe(process.stderr, stderr_buffer),
        )
        return self._SSHShellHandle(
            process=process,
            stdout_task=stdout_task,
            stderr_task=stderr_task,
            stdout_buffer=stdout_buffer,
            stderr_buffer=stderr_buffer,
        )

    async def read_file(self, path: str) -> bytes:
        await self.wait_until_ready()
        temp_fd, temp_path = tempfile.mkstemp(prefix="agentscope-ssh-read-")
        os.close(temp_fd)
        try:
            result = await self._run_local_command(
                [
                    *self._scp_base_command(),
                    self._remote_spec(self.ssh_target, path),
                    temp_path,
                ],
            )
            if not result.ok():
                raise FileNotFoundError(
                    result.stderr.decode("utf-8", errors="replace").strip()
                    or f"failed to copy remote file: {path}",
                )
            async with aiofiles.open(temp_path, mode="rb") as file_obj:
                return await file_obj.read()
        finally:
            try:
                os.remove(temp_path)
            except FileNotFoundError:
                pass

    async def write_file(self, path: str, data: bytes) -> None:
        await self.wait_until_ready()
        parent = self.dirname(path)
        if parent:
            await self.ensure_dir(parent)

        temp_fd, temp_path = tempfile.mkstemp(prefix="agentscope-ssh-write-")
        os.close(temp_fd)
        try:
            async with aiofiles.open(temp_path, mode="wb") as file_obj:
                await file_obj.write(data)
            result = await self._run_local_command(
                [
                    *self._scp_base_command(),
                    temp_path,
                    self._remote_spec(self.ssh_target, path),
                ],
            )
            if not result.ok():
                raise OSError(
                    result.stderr.decode("utf-8", errors="replace").strip()
                    or f"failed to copy file to remote path: {path}",
                )
        finally:
            try:
                os.remove(temp_path)
            except FileNotFoundError:
                pass

    async def ensure_dir(self, path: str) -> None:
        await self.wait_until_ready()
        result = await self.exec_shell(["mkdir", "-p", path])
        if not result.ok():
            raise OSError(
                result.stderr.decode("utf-8", errors="replace").strip()
                or f"failed to create remote directory: {path}",
            )

    async def upload_directory(self, local_dir: str, dest_dir: str) -> None:
        await self.wait_until_ready()
        if not os.path.isdir(local_dir):
            raise FileNotFoundError(f"local directory not found: {local_dir}")
        await self.ensure_dir(dest_dir)
        result = await self._run_local_command(
            [
                *self._scp_base_command(),
                "-r",
                os.path.join(local_dir, "."),
                self._remote_spec(self.ssh_target, dest_dir),
            ],
        )
        if not result.ok():
            raise OSError(
                result.stderr.decode("utf-8", errors="replace").strip()
                or f"failed to upload directory to remote path: {dest_dir}",
            )

    async def write_stream(
        self,
        path: str,
        stream: AsyncIterator[bytes],
    ) -> None:
        await self.wait_until_ready()
        temp_fd, temp_path = tempfile.mkstemp(prefix="agentscope-ssh-stream-write-")
        os.close(temp_fd)
        try:
            async with aiofiles.open(temp_path, mode="wb") as file_obj:
                async for chunk in stream:
                    await file_obj.write(chunk)
            async with aiofiles.open(temp_path, mode="rb") as file_obj:
                await self.write_file(path, await file_obj.read())
        finally:
            try:
                os.remove(temp_path)
            except FileNotFoundError:
                pass

    async def read_stream(
        self,
        path: str,
        chunk_size: int = DEFAULT_READ_CHUNK_SIZE,
    ) -> AsyncIterator[bytes]:
        await self.wait_until_ready()
        temp_fd, temp_path = tempfile.mkstemp(prefix="agentscope-ssh-stream-read-")
        os.close(temp_fd)
        try:
            result = await self._run_local_command(
                [
                    *self._scp_base_command(),
                    self._remote_spec(self.ssh_target, path),
                    temp_path,
                ],
            )
            if not result.ok():
                raise FileNotFoundError(
                    result.stderr.decode("utf-8", errors="replace").strip()
                    or f"failed to copy remote file: {path}",
                )
            async with aiofiles.open(temp_path, mode="rb") as file_obj:
                while True:
                    chunk = await file_obj.read(chunk_size)
                    if not chunk:
                        break
                    yield chunk
        finally:
            try:
                os.remove(temp_path)
            except FileNotFoundError:
                pass


async def _terminate_process(process: asyncio.subprocess.Process) -> None:
    """Terminate one local subprocess and its process group."""
    if process.returncode is None:
        if os.name != "nt":
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await process.wait()
        else:
            process.kill()
            await process.wait()
