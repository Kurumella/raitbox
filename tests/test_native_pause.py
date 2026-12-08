"""Native pause/resume: MicroVM suspend/resume and Runtime session storage."""

from __future__ import annotations

from typing import Any

import pytest

from raitbox import Sandbox
from raitbox.backends import microvm as microvm_mod
from raitbox.backends.agentcore_runtime import AgentCoreRuntimeBackend, persistent_mount_paths
from raitbox.backends.microvm import MicroVMBackend
from raitbox.core import session_pool
from raitbox.core.errors import SandboxException
from tests.test_agentcore_runtime import RUNTIME_ARN, FakeRuntimeClient
from tests.test_microvm import IMAGE_ARN, FakeHttp

# -- MicroVM ---------------------------------------------------------------


class _NotFound(Exception):
    response = {"Error": {"Code": "ResourceNotFoundException"}}  # noqa: RUF012


class StatefulMicroVMClient:
    """Fake lambda-microvms client with a real state machine for suspend/resume."""

    def __init__(self) -> None:
        self.state = "RUNNING"
        self.calls: list[str] = []
        self.last_run: dict[str, Any] = {}

    def run_microvm(self, **kw: Any):
        self.last_run = kw
        return {"microvmId": "mv-abc", "endpoint": "mv-abc.example", "state": "PENDING"}

    def get_microvm(self, **kw: Any):
        if kw["microvmIdentifier"] != "mv-abc":
            raise _NotFound("no such microvm")
        return {
            "microvmId": "mv-abc",
            "state": self.state,
            "endpoint": "mv-abc.example",
            "imageArn": IMAGE_ARN,
        }

    def suspend_microvm(self, **kw: Any):
        self.calls.append("suspend")
        self.state = "SUSPENDED"
        return {}

    def resume_microvm(self, **kw: Any):
        self.calls.append("resume")
        assert self.state == "SUSPENDED", "resume only from SUSPENDED"
        self.state = "RUNNING"
        return {}

    def create_microvm_auth_token(self, **kw: Any):
        return {"authToken": {"X-aws-proxy-auth": "tok"}}

    def terminate_microvm(self, **kw: Any):
        self.calls.append("terminate")
        self.state = "TERMINATED"
        return {}


@pytest.fixture
def mv(monkeypatch):
    monkeypatch.setattr(microvm_mod, "MicroVMHttpClient", FakeHttp)
    client = StatefulMicroVMClient()
    backend = MicroVMBackend.open(
        template=IMAGE_ARN,
        timeout=600,
        envs=None,
        metadata=None,
        region_name=None,
        profile_name=None,
        client=client,
    )
    return Sandbox(_backend=backend), client


def test_microvm_pause_suspends_without_s3(mv, monkeypatch):
    sbx, client = mv
    # No snapshot bucket configured: a native pause must not need one.
    monkeypatch.delenv("RAITBOX_SNAPSHOT_BUCKET", raising=False)
    assert sbx.pause() == "mv-abc"
    assert client.calls == ["suspend"]
    assert client.state == "SUSPENDED"
    assert sbx.is_running() is False  # paused is resumable, not running
    assert "terminate" not in client.calls
    # The atexit cost guardrail leaves a still-paused sandbox alone.
    session_pool._live["mv-abc"]()
    assert "terminate" not in client.calls


def test_microvm_resume_resumes_same_vm(mv):
    sbx, client = mv
    sbx.pause()
    resumed = Sandbox.resume("mv-abc", backend="microvm", client=client)
    assert resumed.sandbox_id == "mv-abc"
    assert client.calls == ["suspend", "resume"]
    assert client.state == "RUNNING"
    assert resumed.run_code("print(6*7)").logs.stdout == ["42\n"]


def test_microvm_connect_resumes_paused_vm(mv):
    sbx, client = mv
    sbx.pause()
    Sandbox.connect("mv-abc", backend="microvm", client=client)
    assert client.calls == ["suspend", "resume"]


def test_microvm_resume_unknown_id_falls_back_to_s3_snapshot(mv, monkeypatch):
    _, client = mv
    restored: list[str] = []
    from raitbox.core import persistence

    monkeypatch.setattr(
        persistence, "load_snapshot", lambda b, sid, bucket=None: restored.append(sid)
    )
    Sandbox.resume("snap-123", backend="microvm", client=client, template=IMAGE_ARN)
    assert restored == ["snap-123"]  # a fresh VM got the S3 files


def test_microvm_resume_dead_vm_raises(mv):
    sbx, client = mv
    sbx.kill()
    with pytest.raises(SandboxException):
        Sandbox.resume("mv-abc", backend="microvm", client=client)


def test_context_manager_keeps_paused_sandbox(mv):
    sbx, client = mv
    with sbx:
        sbx.pause()
    assert "terminate" not in client.calls


def test_explicit_bucket_forces_s3_snapshot(mv, monkeypatch):
    sbx, client = mv
    saved: list[str] = []
    from raitbox.core import persistence

    monkeypatch.setattr(
        persistence, "save_snapshot", lambda b, bucket=None: saved.append(bucket) or b.sandbox_id
    )
    sbx.pause(bucket="my-bucket")
    assert saved == ["my-bucket"]
    assert client.calls == ["terminate"]  # the S3 path kills the source sandbox


def test_run_passes_image_version(monkeypatch):
    monkeypatch.setattr(microvm_mod, "MicroVMHttpClient", FakeHttp)
    client = StatefulMicroVMClient()
    MicroVMBackend.open(
        template=IMAGE_ARN,
        template_version="3",
        timeout=60,
        envs=None,
        metadata=None,
        region_name=None,
        profile_name=None,
        client=client,
    )
    assert client.last_run["imageVersion"] == "3"


# -- AgentCore Runtime ------------------------------------------------------


class FakeControl:
    def __init__(self, fs: list[dict[str, Any]] | None = None, fail: bool = False) -> None:
        self.fs = fs or []
        self.fail = fail
        self.calls = 0

    def get_agent_runtime(self, **kw: Any):
        self.calls += 1
        assert kw["agentRuntimeId"] == "demo"
        if self.fail:
            raise PermissionError("AccessDenied")
        return {"filesystemConfigurations": self.fs}


SESSION_STORAGE = [{"sessionStorage": {"mountPath": "/mnt/workspace"}}]


def _runtime(control: FakeControl, envs: dict[str, str] | None = None, **kw: Any):
    client = FakeRuntimeClient()
    backend = AgentCoreRuntimeBackend.open(
        template=RUNTIME_ARN,
        timeout=300,
        envs=envs,
        metadata=None,
        region_name="us-west-2",
        profile_name=None,
        client=client,
        control_client=control,
        **kw,
    )
    return Sandbox(_backend=backend), client


def test_persistent_mount_paths():
    assert persistent_mount_paths(
        {
            "filesystemConfigurations": [
                {"sessionStorage": {"mountPath": "/mnt/workspace"}},
                {
                    "s3BucketMount": {
                        "bucket": "b",
                        "prefix": "s/{runtimeSessionId}/",
                        "mountPath": "/mnt/s3",
                    }
                },
                {"s3BucketMount": {"bucket": "b", "prefix": "shared/", "mountPath": "/mnt/shared"}},
                {"efsAccessPoint": {"accessPointArn": "ap", "mountPath": "/mnt/efs"}},
                {"capacityProviderVolume": {"volumeName": "v", "mountPath": "/mnt/ebs"}},
            ]
        }
    ) == ["/mnt/workspace", "/mnt/s3", "/mnt/ebs"]


def test_runtime_pause_with_session_storage_stops_session(monkeypatch):
    monkeypatch.delenv("RAITBOX_SNAPSHOT_BUCKET", raising=False)
    sbx, client = _runtime(FakeControl(SESSION_STORAGE))
    sid = sbx.pause()
    assert sid == sbx.sandbox_id
    assert client.stopped == [sid]
    assert sbx.is_running() is False


def test_runtime_resume_reuses_session_id():
    control = FakeControl(SESSION_STORAGE)
    sbx, client = _runtime(control)
    sid = sbx.pause()
    resumed = Sandbox.resume(
        sid,
        backend="agentcore-runtime",
        template=RUNTIME_ARN,
        client=client,
        control_client=control,
        envs={"TOKEN": "x"},
    )
    assert resumed.sandbox_id == sid
    # envs are re-exported on resume (the session's /tmp did not survive).
    assert resumed.commands.run("echo $TOKEN").stdout.strip() == "x"
    assert client.sessions[-1] == sid


def test_runtime_without_persistent_storage_uses_s3(monkeypatch):
    sbx, _ = _runtime(FakeControl([]))
    assert sbx._backend.supports_native_pause() is False
    saved: list[str] = []
    from raitbox.core import persistence

    monkeypatch.setattr(
        persistence, "save_snapshot", lambda b, bucket=None: saved.append("s3") or b.sandbox_id
    )
    sbx.pause()
    assert saved == ["s3"]


def test_runtime_detection_failure_falls_back(monkeypatch):
    sbx, _ = _runtime(FakeControl(SESSION_STORAGE, fail=True))
    assert sbx._backend.persistent_paths() == []


def test_runtime_explicit_persistent_paths_skip_detection():
    control = FakeControl([])
    sbx, _ = _runtime(control, persistent_paths=["/mnt/workspace"])
    assert sbx._backend.supports_native_pause() is True
    assert control.calls == 0


def test_runtime_kill_deletes_capacity_provider_session():
    class InstancesClient(FakeRuntimeClient):
        def __init__(self) -> None:
            super().__init__()
            self.deleted: list[tuple[str, str]] = []

        def delete_capacity_provider_session(self, **kw: Any):
            self.deleted.append((kw["capacityProviderId"], kw["sessionId"]))
            return {}

    client = InstancesClient()
    backend = AgentCoreRuntimeBackend.open(
        template=RUNTIME_ARN,
        timeout=300,
        envs=None,
        metadata=None,
        region_name="us-west-2",
        profile_name=None,
        client=client,
        capacity_provider_id="cp-123456789012",
    )
    backend.kill()
    assert client.stopped == [backend.sandbox_id]
    assert client.deleted == [("cp-123456789012", backend.sandbox_id)]


async def test_async_context_manager_keeps_paused_sandbox(mv):
    from raitbox import AsyncSandbox

    sbx, client = mv
    async with AsyncSandbox(sbx) as asbx:
        await asbx.pause()
    assert "terminate" not in client.calls


# -- review fixes ---------------------------------------------------------------


def test_paused_then_used_sandbox_is_killed_on_exit(mv):
    sbx, client = mv
    with sbx:
        sbx.pause()
        client.state = "RUNNING"  # traffic auto-resumed it (idle policy autoResume)
    assert client.calls[-1] == "terminate"


def test_atexit_reclaims_resumed_sandbox(mv):
    sbx, client = mv
    sbx.pause()
    client.state = "RUNNING"
    session_pool._live["mv-abc"]()
    assert client.calls[-1] == "terminate"


def test_static_is_running_does_not_resume(mv):
    sbx, client = mv
    sbx.pause()
    assert Sandbox.is_running("mv-abc", backend="microvm", client=client) is False
    assert "resume" not in client.calls
    Sandbox.kill("mv-abc", backend="microvm", client=client)
    assert client.calls == ["suspend", "terminate"]


def test_resume_of_dead_vm_id_falls_back_to_s3(mv, monkeypatch):
    sbx, client = mv
    sbx.kill()  # e.g. the VM an S3 snapshot was taken from
    restored: list[str] = []
    from raitbox.core import persistence

    monkeypatch.setattr(
        persistence, "load_snapshot", lambda b, sid, bucket=None: restored.append(sid)
    )
    client.state = "RUNNING"  # the fresh VM the fallback launches
    orig = client.get_microvm
    calls = {"n": 0}

    def get_microvm(**kw):
        calls["n"] += 1
        info = orig(**kw)
        if calls["n"] == 1:
            info["state"] = "TERMINATED"  # first lookup: the snapshot's old VM
        return info

    client.get_microvm = get_microvm
    Sandbox.resume("mv-abc", backend="microvm", client=client, template=IMAGE_ARN)
    assert restored == ["mv-abc"]


def test_existing_s3_snapshot_wins_over_native_resume(mv, monkeypatch):
    _, client = mv
    from raitbox.core import persistence

    monkeypatch.setattr(persistence, "snapshot_exists", lambda sid, bucket=None: True)
    restored: list[str] = []
    monkeypatch.setattr(
        persistence, "load_snapshot", lambda b, sid, bucket=None: restored.append(sid)
    )
    Sandbox.resume("mv-abc", backend="microvm", client=client, template=IMAGE_ARN)
    assert restored == ["mv-abc"]
    assert "resume" not in client.calls


def test_pause_already_suspended_vm_is_a_noop_suspend(mv):
    sbx, client = mv
    client.state = "SUSPENDED"  # the idle policy got there first
    sbx.pause()
    assert "suspend" not in client.calls


def test_configured_bucket_never_overrides_runtime_native_pause(monkeypatch):
    # The S3 snapshot only covers the working dir; it would drop session storage.
    monkeypatch.setenv("RAITBOX_SNAPSHOT_BUCKET", "snap-bucket")
    sbx, client = _runtime(FakeControl(SESSION_STORAGE))
    from raitbox.core import persistence

    def no_s3(*a, **k):
        raise AssertionError("S3 snapshot must not be used")

    monkeypatch.setattr(persistence, "save_snapshot", no_s3)
    sid = sbx.pause()
    assert client.stopped == [sid]


def test_microvm_pause_ignores_configured_bucket(mv, monkeypatch):
    sbx, client = mv
    monkeypatch.setenv("RAITBOX_SNAPSHOT_BUCKET", "snap-bucket")
    sbx.pause()
    assert client.calls == ["suspend"]


def test_runtime_envs_survive_pause_on_same_object(monkeypatch):
    monkeypatch.delenv("RAITBOX_SNAPSHOT_BUCKET", raising=False)
    import os
    import tempfile

    sbx, _ = _runtime(FakeControl(SESSION_STORAGE), envs={"A": "1"})
    sbx.pause()
    # The fake runs locally; emulate the new compute's empty /tmp.
    env_file = os.path.join(tempfile.gettempdir(), ".raitbox_env")
    if os.path.exists(env_file):
        os.remove(env_file)
    assert sbx.commands.run("echo $A").stdout.strip() == "1"


def test_runtime_transient_detection_error_is_not_cached():
    class Flaky(FakeControl):
        def get_agent_runtime(self, **kw):
            self.calls += 1
            if self.calls == 1:
                from botocore.exceptions import ClientError

                raise ClientError({"Error": {"Code": "ThrottlingException"}}, "GetAgentRuntime")
            return {"filesystemConfigurations": SESSION_STORAGE}

    control = Flaky()
    sbx, _ = _runtime(control)
    assert sbx._backend.persistent_paths() == []
    assert sbx._backend.persistent_paths() == ["/mnt/workspace"]


def test_runtime_access_denied_is_cached():
    class Denied(FakeControl):
        def get_agent_runtime(self, **kw):
            self.calls += 1
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "GetAgentRuntime")

    control = Denied()
    sbx, _ = _runtime(control)
    sbx._backend.persistent_paths()
    sbx._backend.persistent_paths()
    assert control.calls == 1


def test_static_lookups_do_not_take_ownership(mv):
    sbx, client = mv
    sbx.pause()
    Sandbox.is_running("mv-abc", backend="microvm", client=client)
    Sandbox.get_info("mv-abc", backend="microvm", client=client)
    for killer in list(session_pool._live.values()):
        killer()  # the atexit guard
    assert "terminate" not in client.calls


def test_connect_without_resume_keeps_paused_vm(mv):
    sbx, client = mv
    sbx.pause()
    with Sandbox.connect("mv-abc", backend="microvm", client=client, resume=False):
        pass
    assert client.calls == ["suspend"]


def test_runtime_open_shell_after_pause_marks_running(monkeypatch):
    monkeypatch.delenv("RAITBOX_SNAPSHOT_BUCKET", raising=False)
    sbx, _ = _runtime(FakeControl(SESSION_STORAGE))
    sbx.pause()

    class Shell:
        def open_shell(self, arn, **kw):
            return "shell"

    sbx._backend._shell_client = Shell()
    assert sbx._backend.open_shell() == "shell"
    assert sbx.is_running() is True  # exit/atexit will stop it again
