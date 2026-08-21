"""Per-user, read-only MemPalace process lifecycle and JSON-RPC stdio transport."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .a2a_knowledge_agent import AuthenticatedUserContext
from .tenancy import UserStorage


class MemPalaceProcessError(RuntimeError):
    """A safe failure at the internal MemPalace process boundary."""


class JsonRpcTransportError(MemPalaceProcessError):
    """Invalid, unavailable, or timed-out JSON-RPC stdio response."""


class ProcessLike(Protocol):
    stdin: Any
    stdout: Any
    stderr: Any

    def poll(self) -> int | None: ...

    def terminate(self) -> None: ...

    def wait(self, timeout: float | None = None) -> int | None: ...

    def kill(self) -> None: ...


@dataclass(frozen=True, slots=True)
class MemPalaceProcessConfig:
    """Pinned executable plus bounded process and transport policy."""

    executable: Path
    version: str
    request_timeout: float = 5.0
    startup_timeout: float = 10.0
    shutdown_timeout: float = 2.0
    max_line_bytes: int = 1_048_576
    max_stderr_bytes: int = 16_384
    restart_backoff: float = 0.25
    environment_allowlist: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        executable = Path(self.executable)
        if not executable.is_absolute():
            raise ValueError("MemPalace executable must be an absolute pinned path")
        if not self.version or self.version != "3.7.1":
            raise ValueError("MemPalace version must be pinned to supported stable 3.7.1")
        if executable.name != "mempalace-mcp":
            raise ValueError("MemPalace executable must be mempalace-mcp")
        limits = (
            self.request_timeout,
            self.startup_timeout,
            self.shutdown_timeout,
            self.max_line_bytes,
            self.max_stderr_bytes,
        )
        if any(isinstance(value, bool) or value <= 0 for value in limits):
            raise ValueError("MemPalace process limits must be positive")
        if self.restart_backoff < 0:
            raise ValueError("MemPalace restart backoff cannot be negative")
        object.__setattr__(self, "executable", executable)


class JsonRpcStdioTransport:
    """Serialized newline-delimited JSON-RPC over one child process's stdio."""

    def __init__(
        self,
        process: ProcessLike,
        *,
        request_timeout: float,
        max_line_bytes: int,
        max_stderr_bytes: int,
        on_failure: Callable[[], None] | None = None,
    ) -> None:
        self._process = process
        self._request_timeout = request_timeout
        self._max_line_bytes = max_line_bytes
        self._max_stderr_bytes = max_stderr_bytes
        self._request_lock = threading.Lock()
        self._responses: queue.Queue[bytes | BaseException] = queue.Queue()
        self._closed = False
        self._on_failure = on_failure or self._terminate_process
        self._failure_lock = threading.Lock()
        self._failure_reported = False
        self._terminal_error: JsonRpcTransportError | None = None
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def __call__(self, request: dict[str, Any]) -> dict[str, Any]:
        return self.request(request)

    def request(
        self, request: Mapping[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        if "id" not in request:
            raise JsonRpcTransportError("JSON-RPC request requires an id")
        request_id = request["id"]
        with self._request_lock:
            self._ensure_live()
            self._write(request)
            deadline = time.monotonic() + (
                self._request_timeout if timeout is None else timeout
            )
            while True:
                response = self._read_message(deadline)
                if "id" not in response:
                    if _is_json_rpc_notification(response):
                        continue
                    self._fail()
                    raise JsonRpcTransportError("MemPalace returned an invalid JSON-RPC message")
                response_id = response["id"]
                if type(response_id) is not type(request_id) or response_id != request_id:
                    self._fail()
                    raise JsonRpcTransportError("MemPalace JSON-RPC response id mismatch")
                if response.get("jsonrpc") != "2.0":
                    self._fail()
                    raise JsonRpcTransportError(
                        "MemPalace returned an invalid JSON-RPC version"
                    )
                return response

    def notify(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        with self._request_lock:
            self._ensure_live()
            message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                message["params"] = dict(params)
            self._write(message)

    @property
    def stderr_tail(self) -> str:
        return ""

    @property
    def is_usable(self) -> bool:
        """Whether another request can safely use this synchronized stream."""
        return not self._closed and self._process.poll() is None

    def close(self) -> None:
        self._closed = True
        try:
            self._process.stdin.close()
        except (AttributeError, OSError):
            pass

    def _write(self, message: Mapping[str, Any]) -> None:
        try:
            payload = json.dumps(dict(message), separators=(",", ":")).encode() + b"\n"
        except (TypeError, ValueError) as exc:
            raise JsonRpcTransportError("JSON-RPC request is not serializable") from exc
        if len(payload) > self._max_line_bytes:
            raise JsonRpcTransportError("MemPalace JSON-RPC request exceeds line limit")
        try:
            self._process.stdin.write(payload)
            self._process.stdin.flush()
        except (AttributeError, BrokenPipeError, OSError, ValueError):
            raise JsonRpcTransportError("MemPalace JSON-RPC stdin is unavailable") from None

    def _ensure_live(self) -> None:
        if self._closed and self._terminal_error is not None:
            raise self._terminal_error
        if self._closed or self._process.poll() is not None:
            raise JsonRpcTransportError("MemPalace process is not running")

    def _read_message(self, deadline: float) -> dict[str, Any]:
        try:
            item = self._responses.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            self._fail()
            raise JsonRpcTransportError("MemPalace JSON-RPC request timed out") from None
        if isinstance(item, JsonRpcTransportError):
            self._fail()
            raise item
        if isinstance(item, BaseException):
            self._fail()
            raise JsonRpcTransportError("MemPalace JSON-RPC stream closed") from None
        try:
            response = json.loads(item)
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._fail()
            raise JsonRpcTransportError("MemPalace returned malformed JSON") from None
        if not isinstance(response, dict):
            self._fail()
            raise JsonRpcTransportError("MemPalace JSON-RPC response must be an object")
        return response

    def _fail(self, error: JsonRpcTransportError | None = None) -> None:
        with self._failure_lock:
            self._closed = True
            if error is not None and self._terminal_error is None:
                self._terminal_error = error
            if self._failure_reported:
                return
            self._failure_reported = True
        try:
            self._on_failure()
        except Exception:  # noqa: BLE001 - failure cleanup cannot mask boundary error
            return

    def _terminate_process(self) -> None:
        if self._process.poll() is None:
            self._process.terminate()

    def _read_stdout(self) -> None:
        try:
            while not self._closed:
                line = self._process.stdout.readline(self._max_line_bytes + 1)
                if not line:
                    self._responses.put(EOFError())
                    return
                if len(line) > self._max_line_bytes or not line.endswith(b"\n"):
                    error = JsonRpcTransportError(
                        "MemPalace JSON-RPC response exceeds line limit"
                    )
                    self._fail(error)
                    self._responses.put(error)
                    return
                try:
                    message = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    error = JsonRpcTransportError("MemPalace returned malformed JSON")
                    self._fail(error)
                    self._responses.put(error)
                    return
                if not isinstance(message, dict):
                    error = JsonRpcTransportError(
                        "MemPalace JSON-RPC response must be an object"
                    )
                    self._fail(error)
                    self._responses.put(error)
                    return
                self._responses.put(line)
        except Exception as exc:  # noqa: BLE001 - reader must wake waiting requests
            self._responses.put(exc)

    def _read_stderr(self) -> None:
        try:
            while not self._closed:
                chunk = self._process.stderr.read(4096)
                if not chunk:
                    return
        except (AttributeError, OSError, ValueError):
            return


def _is_json_rpc_notification(message: Mapping[str, Any]) -> bool:
    params = message.get("params")
    return (
        message.get("jsonrpc") == "2.0"
        and isinstance(message.get("method"), str)
        and ("params" not in message or isinstance(params, (Mapping, list)))
    )


class _DirectoryHandle:
    def __init__(self, descriptor: int) -> None:
        self.descriptor: int | None = descriptor
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            descriptor, self.descriptor = self.descriptor, None
        if descriptor is not None:
            os.close(descriptor)


@dataclass(slots=True)
class _ManagedProcess:
    user_id: str
    palace_root: Path
    process: ProcessLike
    transport: JsonRpcStdioTransport
    palace_handle: _DirectoryHandle


class MemPalaceProcessManager:
    """Own exactly one audited read-only MemPalace process per authenticated user."""

    def __init__(
        self,
        config: MemPalaceProcessConfig,
        *,
        storage_for_user: Callable[[str], UserStorage],
        popen: Callable[..., ProcessLike] = subprocess.Popen,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._storage_for_user = storage_for_user
        self._popen = popen
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.RLock()
        self._user_locks: dict[str, threading.RLock] = {}
        self._processes: dict[str, _ManagedProcess] = {}
        self._last_failure: dict[str, float] = {}
        self._closed = False

    def transport_for(self, user: AuthenticatedUserContext) -> JsonRpcStdioTransport:
        if not isinstance(user, AuthenticatedUserContext) or not user.user_id:
            raise TypeError("authenticated user context is required")
        with self._lock:
            if self._closed:
                raise MemPalaceProcessError("MemPalace process manager is closed")
            user_lock = self._user_locks.setdefault(user.user_id, threading.RLock())
        with user_lock:
            with self._lock:
                if self._closed:
                    raise MemPalaceProcessError("MemPalace process manager is closed")
            managed = self._processes.get(user.user_id)
            if managed is not None and managed.transport.is_usable:
                return managed.transport
            if managed is not None:
                self._cleanup(managed)
                self._processes.pop(user.user_id, None)
                self._last_failure[user.user_id] = self._clock()
            self._apply_backoff(user.user_id)
            storage = self._storage_for_user(user.user_id)
            palace_root, palace_handle = _open_palace_root(storage)
            managed = self._start(user.user_id, palace_root, palace_handle)
            self._processes[user.user_id] = managed
            return managed.transport

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            user_locks = tuple(self._user_locks.items())
        for user_id, user_lock in user_locks:
            with user_lock:
                managed = self._processes.pop(user_id, None)
                if managed is not None:
                    self._cleanup(managed)

    def _start(
        self, user_id: str, palace_root: Path, palace_handle: _DirectoryHandle
    ) -> _ManagedProcess:
        descriptor = palace_handle.descriptor
        if descriptor is None:  # pragma: no cover - internal invariant
            raise MemPalaceProcessError("MemPalace directory handle is unavailable")
        argv = [
            str(self._config.executable),
            "--palace",
            f"/dev/fd/{descriptor}",
            "--read-only",
        ]
        environment = {
            name: os.environ[name]
            for name in self._config.environment_allowlist
            if name in os.environ
        }
        process: ProcessLike | None = None
        try:
            process = self._popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                env=environment,
                close_fds=True,
                pass_fds=(descriptor,),
            )
            transport = JsonRpcStdioTransport(
                process,
                request_timeout=self._config.request_timeout,
                max_line_bytes=self._config.max_line_bytes,
                max_stderr_bytes=self._config.max_stderr_bytes,
                on_failure=lambda: self._failed_process(process, palace_handle),
            )
            self._initialize(transport)
            return _ManagedProcess(user_id, palace_root, process, transport, palace_handle)
        except BaseException:
            self._last_failure[user_id] = self._clock()
            if process is not None:
                _stop_process(process, self._config.shutdown_timeout)
            palace_handle.close()
            raise

    def _failed_process(
        self, process: ProcessLike, palace_handle: _DirectoryHandle
    ) -> None:
        _stop_process(process, self._config.shutdown_timeout)
        palace_handle.close()

    def _cleanup(self, managed: _ManagedProcess) -> None:
        managed.transport.close()
        _stop_process(managed.process, self._config.shutdown_timeout)
        managed.palace_handle.close()

    def _initialize(self, transport: JsonRpcStdioTransport) -> None:
        response = transport.request(
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "synapse", "version": "0.1.0"},
                },
            },
            timeout=self._config.startup_timeout,
        )
        result = response.get("result")
        if "error" in response or not isinstance(result, Mapping):
            raise MemPalaceProcessError("MemPalace initialize handshake failed")
        server_info = result.get("serverInfo")
        if (
            not isinstance(server_info, Mapping)
            or server_info.get("version") != self._config.version
        ):
            raise MemPalaceProcessError("MemPalace server version does not match pinned version")
        transport.notify("notifications/initialized")
        tools_response = transport.request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            timeout=self._config.startup_timeout,
        )
        tools_result = tools_response.get("result")
        tools = tools_result.get("tools") if isinstance(tools_result, Mapping) else None
        if not isinstance(tools, list):
            raise MemPalaceProcessError("MemPalace tools/list returned an invalid tool registry")
        names: set[str] = set()
        for item in tools:
            if isinstance(item, Mapping) and isinstance(item.get("name"), str):
                names.add(item["name"])
        if names != {"mempalace_search"} or len(tools) != 1:
            raise MemPalaceProcessError("MemPalace exposed unexpected tools in read-only mode")

    def _apply_backoff(self, user_id: str) -> None:
        failed_at = self._last_failure.get(user_id)
        if failed_at is None:
            return
        remaining = self._config.restart_backoff - (self._clock() - failed_at)
        if remaining > 0:
            self._sleep(remaining)


def _open_palace_root(storage: UserStorage) -> tuple[Path, _DirectoryHandle]:
    if not isinstance(storage, UserStorage):
        raise TypeError("storage resolver must return UserStorage")
    storage_root = storage.root.expanduser()
    if not storage_root.is_absolute():
        raise ValueError("user storage root must be absolute")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        root_fd = _open_directory_chain(storage_root, flags)
        try:
            palace_fd = os.open("mem-palace", flags, dir_fd=root_fd)
        finally:
            os.close(root_fd)
    except OSError as exc:
        raise ValueError("user storage and MemPalace directories must exist without symlinks") from exc
    return storage_root / "mem-palace", _DirectoryHandle(palace_fd)


def _open_directory_chain(path: Path, flags: int) -> int:
    descriptor = os.open(os.sep, flags)
    try:
        for component in path.absolute().parts[1:]:
            parent = descriptor
            descriptor = os.open(component, flags, dir_fd=parent)
            os.close(parent)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _stop_process(process: ProcessLike, timeout: float) -> None:
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=timeout)
    except (OSError, subprocess.TimeoutExpired, TimeoutError):
        try:
            process.kill()
            process.wait(timeout=timeout)
        except (OSError, subprocess.TimeoutExpired, TimeoutError):
            pass
