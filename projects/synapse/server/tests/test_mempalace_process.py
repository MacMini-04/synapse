from __future__ import annotations

import io
import json
import os
import queue
import threading
import time
from pathlib import Path

import pytest

from synapse.a2a_knowledge_agent import AuthenticatedUserContext
from synapse.mempalace_process import (
    JsonRpcStdioTransport,
    JsonRpcTransportError,
    MemPalaceProcessConfig,
    MemPalaceProcessError,
    MemPalaceProcessManager,
)
from synapse.mempalace_recall import MemPalaceRecallAdapter
from synapse.tenancy import UserStorage


class ScriptedStdout:
    def __init__(self) -> None:
        self.lines: queue.Queue[bytes] = queue.Queue()

    def readline(self, size: int = -1) -> bytes:
        line = self.lines.get(timeout=1)
        return line if size < 0 else line[:size]

    def push(self, message: object) -> None:
        self.lines.put(json.dumps(message).encode() + b"\n")


class ScriptedStdin:
    def __init__(self, process: FakeProcess) -> None:
        self.process = process

    def write(self, data: bytes) -> int:
        request = json.loads(data)
        self.process.requests.append(request)
        if "id" not in request:
            return len(data)
        if request["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "MemPalace", "version": self.process.server_version}}
        elif request["method"] == "tools/list":
            result = {"tools": self.process.tools}
        elif request["method"] == "tools/call":
            result = {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {"results": [{"drawer_id": "drawer-1", "text": "Found memory"}]}
                        ),
                    }
                ],
                "isError": False,
            }
        else:
            result = {}
        self.process.stdout.push({"jsonrpc": "2.0", "id": request["id"], "result": result})
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None


class FakeProcess:
    def __init__(self, tools=None, server_version="3.7.1") -> None:
        self.stdout = ScriptedStdout()
        self.stderr = io.BytesIO()
        self.stdin = ScriptedStdin(self)
        self.requests: list[dict] = []
        self.returncode = None
        self.terminated = False
        self.tools = tools or [{"name": "mempalace_search"}]
        self.server_version = server_version

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9


class PopenSpy:
    def __init__(self, process_factory=FakeProcess) -> None:
        self.calls = []
        self.processes = []
        self.process_factory = process_factory

    def __call__(self, argv, **kwargs):
        process = self.process_factory()
        self.calls.append((argv, kwargs))
        self.processes.append(process)
        return process


def test_manager_starts_pinned_read_only_argv_for_authenticated_users(tmp_path: Path):
    storage = UserStorage((tmp_path / "users" / "usr_alice").resolve())
    storage.mem_palace.mkdir(parents=True)
    popen = PopenSpy()
    manager = MemPalaceProcessManager(
        MemPalaceProcessConfig(
            executable=Path("/opt/mempalace/3.7.1/bin/mempalace-mcp"),
            version="3.7.1",
        ),
        storage_for_user=lambda user_id: storage,
        popen=popen,
    )

    transport = manager.transport_for(AuthenticatedUserContext("usr_alice", "microsoft"))

    assert callable(transport)
    assert popen.calls[0][0] == [
        "/opt/mempalace/3.7.1/bin/mempalace-mcp",
        "--palace",
        f"/dev/fd/{popen.calls[0][1]['pass_fds'][0]}",
        "--read-only",
    ]
    assert popen.calls[0][1]["shell"] is False
    assert popen.calls[0][1]["env"] == {}
    descriptor = popen.calls[0][1]["pass_fds"][0]
    assert popen.calls[0][1]["pass_fds"] == (descriptor,)
    os.fstat(descriptor)
    assert [request["method"] for request in popen.processes[0].requests] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
    ]


def test_managed_transport_is_directly_injectable_into_recall_adapter(tmp_path: Path):
    storage = UserStorage((tmp_path / "users" / "usr_alice").resolve())
    storage.mem_palace.mkdir(parents=True)
    manager = MemPalaceProcessManager(
        config(), storage_for_user=lambda _user_id: storage, popen=PopenSpy()
    )
    transport = manager.transport_for(AuthenticatedUserContext("usr_alice", "microsoft"))

    result = MemPalaceRecallAdapter(transport).recall("memory", limit=3)

    assert result.failure is None
    assert [(hit.provider_id, hit.content) for hit in result.hits] == [
        ("drawer-1", "Found memory")
    ]


def config(**overrides):
    values = {
        "executable": Path("/opt/mempalace/3.7.1/bin/mempalace-mcp"),
        "version": "3.7.1",
        **overrides,
    }
    return MemPalaceProcessConfig(**values)


def direct_transport(process, **overrides):
    values = {
        "request_timeout": 0.02,
        "max_line_bytes": 256,
        "max_stderr_bytes": 64,
        **overrides,
    }
    return JsonRpcStdioTransport(process, **values)


def test_transport_times_out_without_a_response():
    process = FakeProcess()
    process.stdin = io.BytesIO()
    transport = direct_transport(process)

    with pytest.raises(JsonRpcTransportError, match="timed out"):
        transport({"jsonrpc": "2.0", "id": 7, "method": "ping"})

    assert process.terminated


@pytest.mark.parametrize(
    "line, message",
    [
        (b"not-json\n", "malformed JSON"),
        (b'{"jsonrpc":"2.0","id":7,"result":"' + b"x" * 300 + b'"}\n', "line limit"),
    ],
)
def test_transport_rejects_malformed_and_oversized_responses(line, message):
    process = FakeProcess()
    process.stdin = io.BytesIO()
    process.stdout.lines.put(line)
    transport = direct_transport(process)

    with pytest.raises(JsonRpcTransportError, match=message):
        transport({"jsonrpc": "2.0", "id": 7, "method": "ping"})

    assert process.terminated


def test_transport_ignores_valid_notifications_before_matching_response():
    process = FakeProcess()
    process.stdin = io.BytesIO()
    process.stdout.push({"jsonrpc": "2.0", "method": "notifications/progress", "params": {}})
    process.stdout.push({"jsonrpc": "2.0", "id": 7, "result": {"ok": True}})
    transport = direct_transport(process)

    assert transport({"jsonrpc": "2.0", "id": 7, "method": "ping"})["result"] == {
        "ok": True
    }


def test_transport_requires_exact_response_id_type_and_value():
    process = FakeProcess()
    process.stdin = io.BytesIO()
    process.stdout.push({"jsonrpc": "2.0", "id": True, "result": {}})
    transport = direct_transport(process)

    with pytest.raises(JsonRpcTransportError, match="id mismatch"):
        transport({"jsonrpc": "2.0", "id": 1, "method": "ping"})


def test_transport_rejects_oversized_request_before_writing_to_child():
    process = FakeProcess()
    process.stdin = io.BytesIO()
    transport = direct_transport(process, max_line_bytes=80)

    with pytest.raises(JsonRpcTransportError, match="request exceeds line limit"):
        transport(
            {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"text": "x" * 100}}
        )

    assert process.stdin.getvalue() == b""


def test_transport_serializes_concurrent_requests():
    process = FakeProcess()
    active = 0
    maximum = 0
    guard = threading.Lock()

    class DelayedStdin(ScriptedStdin):
        def write(self, data):
            nonlocal active, maximum
            with guard:
                active += 1
                maximum = max(maximum, active)
            result = super().write(data)
            with guard:
                active -= 1
            return result

    process.stdin = DelayedStdin(process)
    transport = direct_transport(process)
    errors = []

    def request(request_id):
        try:
            transport({"jsonrpc": "2.0", "id": request_id, "method": "ping"})
        except JsonRpcTransportError as exc:  # pragma: no cover - assertion reports failures
            errors.append(exc)

    threads = [threading.Thread(target=request, args=(request_id,)) for request_id in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert maximum == 1


def test_manager_rejects_mutating_tool_registry_before_becoming_ready(tmp_path):
    storage = UserStorage((tmp_path / "users" / "usr_alice").resolve())
    storage.mem_palace.mkdir(parents=True)
    popen = PopenSpy(
        lambda: FakeProcess(
            [{"name": "mempalace_search"}, {"name": "mempalace_delete_drawer"}]
        )
    )
    manager = MemPalaceProcessManager(
        config(), storage_for_user=lambda _user_id: storage, popen=popen
    )

    with pytest.raises(MemPalaceProcessError, match="unexpected tools"):
        manager.transport_for(AuthenticatedUserContext("usr_alice", "microsoft"))

    assert popen.processes[0].terminated


def test_manager_rejects_any_extra_tool_even_if_name_looks_read_only(tmp_path):
    storage = UserStorage((tmp_path / "users" / "usr_alice").resolve())
    storage.mem_palace.mkdir(parents=True)
    popen = PopenSpy(
        lambda: FakeProcess([{"name": "mempalace_search"}, {"name": "mempalace_status"}])
    )
    manager = MemPalaceProcessManager(
        config(), storage_for_user=lambda _user_id: storage, popen=popen
    )

    with pytest.raises(MemPalaceProcessError, match="unexpected tools"):
        manager.transport_for(AuthenticatedUserContext("usr_alice", "microsoft"))

    assert popen.processes[0].terminated


def test_manager_rejects_unpinned_server_version_before_becoming_ready(tmp_path):
    storage = UserStorage((tmp_path / "users" / "usr_alice").resolve())
    storage.mem_palace.mkdir(parents=True)
    popen = PopenSpy(lambda: FakeProcess(server_version="3.8.0"))
    manager = MemPalaceProcessManager(
        config(), storage_for_user=lambda _user_id: storage, popen=popen
    )

    with pytest.raises(MemPalaceProcessError, match="version"):
        manager.transport_for(AuthenticatedUserContext("usr_alice", "microsoft"))

    assert popen.processes[0].terminated


def test_manager_restarts_crashed_process_after_injected_backoff(tmp_path):
    storage = UserStorage((tmp_path / "users" / "usr_alice").resolve())
    storage.mem_palace.mkdir(parents=True)
    popen = PopenSpy()
    now = [10.0]
    sleeps = []
    manager = MemPalaceProcessManager(
        config(restart_backoff=2.0),
        storage_for_user=lambda _user_id: storage,
        popen=popen,
        clock=lambda: now[0],
        sleep=sleeps.append,
    )
    user = AuthenticatedUserContext("usr_alice", "microsoft")
    first = manager.transport_for(user)
    popen.processes[0].returncode = 1

    second = manager.transport_for(user)

    assert second is not first
    assert len(popen.processes) == 2
    assert sleeps == [2.0]


def test_manager_restarts_transport_after_timeout_to_avoid_late_response_desync(tmp_path):
    storage = UserStorage((tmp_path / "users" / "usr_alice").resolve())
    storage.mem_palace.mkdir(parents=True)
    popen = PopenSpy()
    manager = MemPalaceProcessManager(
        config(request_timeout=0.01, restart_backoff=0),
        storage_for_user=lambda _user_id: storage,
        popen=popen,
    )
    user = AuthenticatedUserContext("usr_alice", "microsoft")
    first = manager.transport_for(user)
    first_descriptor = popen.calls[0][1]["pass_fds"][0]
    popen.processes[0].stdin = io.BytesIO()

    with pytest.raises(JsonRpcTransportError, match="timed out"):
        first({"jsonrpc": "2.0", "id": 99, "method": "tools/call"})

    assert popen.processes[0].terminated
    with pytest.raises(OSError):
        os.fstat(first_descriptor)
    second = manager.transport_for(user)
    assert second is not first
    assert len(popen.processes) == 2


def test_manager_never_reuses_a_process_across_users(tmp_path):
    storages = {}
    for user_id in ("usr_alice", "usr_bob"):
        storage = UserStorage((tmp_path / "users" / user_id).resolve())
        storage.mem_palace.mkdir(parents=True)
        storages[user_id] = storage
    popen = PopenSpy()
    manager = MemPalaceProcessManager(
        config(), storage_for_user=storages.__getitem__, popen=popen
    )

    alice = manager.transport_for(AuthenticatedUserContext("usr_alice", "microsoft"))
    bob = manager.transport_for(AuthenticatedUserContext("usr_bob", "microsoft"))

    assert alice is not bob
    assert len(popen.processes) == 2
    assert popen.calls[0][0][2].startswith("/dev/fd/")
    assert popen.calls[1][0][2].startswith("/dev/fd/")


def test_manager_shutdown_terminates_every_user_process_and_is_idempotent(tmp_path):
    storages = {}
    for user_id in ("usr_alice", "usr_bob"):
        storage = UserStorage((tmp_path / user_id).resolve())
        storage.mem_palace.mkdir(parents=True)
        storages[user_id] = storage
    popen = PopenSpy()
    manager = MemPalaceProcessManager(
        config(), storage_for_user=storages.__getitem__, popen=popen
    )
    for user_id in storages:
        manager.transport_for(AuthenticatedUserContext(user_id, "microsoft"))

    descriptors = [call[1]["pass_fds"][0] for call in popen.calls]
    manager.close()
    manager.close()

    assert all(process.terminated for process in popen.processes)
    for descriptor in descriptors:
        with pytest.raises(OSError):
            os.fstat(descriptor)
    with pytest.raises(MemPalaceProcessError, match="closed"):
        manager.transport_for(AuthenticatedUserContext("usr_alice", "microsoft"))


def test_manager_inherits_only_explicitly_allowlisted_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-reach-child")
    storage = UserStorage((tmp_path / "usr_alice").resolve())
    storage.mem_palace.mkdir(parents=True)
    popen = PopenSpy()
    manager = MemPalaceProcessManager(
        config(environment_allowlist=("LANG",)),
        storage_for_user=lambda _user_id: storage,
        popen=popen,
    )

    manager.transport_for(
        AuthenticatedUserContext(
            "usr_alice",
            "microsoft",
            {"executable": "/tmp/attacker", "palace": "/tmp/other-user"},
        )
    )

    assert popen.calls[0][1]["env"] == {"LANG": "en_US.UTF-8"}
    assert popen.calls[0][0][0] == "/opt/mempalace/3.7.1/bin/mempalace-mcp"
    assert popen.calls[0][0][2].startswith("/dev/fd/")


def test_manager_rejects_palace_symlink_that_escapes_user_storage(tmp_path):
    storage = UserStorage((tmp_path / "users" / "usr_alice").resolve())
    storage.root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (storage.root / "mem-palace").symlink_to(outside, target_is_directory=True)
    popen = PopenSpy()
    manager = MemPalaceProcessManager(
        config(), storage_for_user=lambda _user_id: storage, popen=popen
    )

    with pytest.raises(ValueError, match="symlink"):
        manager.transport_for(AuthenticatedUserContext("usr_alice", "microsoft"))

    assert popen.calls == []


def test_stderr_content_is_drained_but_never_retained():
    process = FakeProcess()
    process.stderr = io.BytesIO(b"prefix " + b"x" * 100 + b" token=supersecret")
    transport = direct_transport(process, max_stderr_bytes=40)
    deadline = time.monotonic() + 1
    while process.stderr.tell() == 0 and time.monotonic() < deadline:
        time.sleep(0.001)

    assert transport.stderr_tail == ""


def test_one_users_backoff_does_not_block_another_users_startup(tmp_path):
    storages = {}
    for user_id in ("usr_alice", "usr_bob"):
        storage = UserStorage((tmp_path / user_id).resolve())
        storage.mem_palace.mkdir(parents=True)
        storages[user_id] = storage
    sleeping = threading.Event()
    release = threading.Event()

    def sleep(_seconds):
        sleeping.set()
        assert release.wait(timeout=1)

    popen = PopenSpy()
    manager = MemPalaceProcessManager(
        config(restart_backoff=10),
        storage_for_user=storages.__getitem__,
        popen=popen,
        clock=lambda: 0,
        sleep=sleep,
    )
    alice = AuthenticatedUserContext("usr_alice", "microsoft")
    manager.transport_for(alice)
    popen.processes[0].returncode = 1
    alice_thread = threading.Thread(target=manager.transport_for, args=(alice,))
    alice_thread.start()
    assert sleeping.wait(timeout=1)

    bob_done = threading.Event()

    def start_bob():
        manager.transport_for(AuthenticatedUserContext("usr_bob", "microsoft"))
        bob_done.set()

    bob_thread = threading.Thread(target=start_bob)
    bob_thread.start()
    assert bob_done.wait(timeout=1)

    release.set()
    alice_thread.join(timeout=1)
    bob_thread.join(timeout=1)


def test_palace_descriptor_is_closed_when_handshake_fails(tmp_path):
    storage = UserStorage((tmp_path / "usr_alice").resolve())
    storage.mem_palace.mkdir(parents=True)
    popen = PopenSpy(lambda: FakeProcess(server_version="wrong"))
    manager = MemPalaceProcessManager(
        config(), storage_for_user=lambda _user_id: storage, popen=popen
    )

    with pytest.raises(MemPalaceProcessError):
        manager.transport_for(AuthenticatedUserContext("usr_alice", "microsoft"))

    descriptor = popen.calls[0][1]["pass_fds"][0]
    with pytest.raises(OSError):
        os.fstat(descriptor)
