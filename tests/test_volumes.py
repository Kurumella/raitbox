"""Volumes: registration, mount plumbing, and backend guards."""

from __future__ import annotations

import json
from typing import Any

import pytest

from raitbox import InvalidArgumentException, NotSupportedError, Sandbox, Volume, VolumeMount
from raitbox.backends import microvm as microvm_mod
from tests.conftest import FakeCIClient

IMAGE = "arn:aws:lambda:us-east-1:123456789012:microvm-image:raitbox"


class FakeMV:
    meta = type("Meta", (), {"region_name": "eu-west-1"})()

    def __init__(self) -> None:
        self.run_params: dict[str, Any] = {}
        self.terminated: list[str] = []

    def run_microvm(self, **kw: Any):
        self.run_params = kw
        return {"microvmId": "mv-1", "endpoint": "mv-1.on.aws", "state": "PENDING"}

    def get_microvm(self, **kw: Any):
        return {"microvmId": kw["microvmIdentifier"], "state": "RUNNING", "endpoint": "mv-1.on.aws"}

    def create_microvm_auth_token(self, **kw: Any):
        return {"authToken": {"X-aws-proxy-auth": "tok"}}

    def terminate_microvm(self, **kw: Any):
        self.terminated.append(kw["microvmIdentifier"])


class FakeEFS:
    def describe_file_systems(self):
        return {"FileSystems": [{"FileSystemId": "fs-123", "Name": "shared"}]}


def test_create_volume_requires_a_resource():
    with pytest.raises(InvalidArgumentException):
        Sandbox.create_volume("v")
    vol = Sandbox.create_volume("v", file_system_id="fs-123")
    assert isinstance(vol, Volume) and vol.id == "fs-123" and vol.kind == "efs"


def test_list_volumes_with_fake_efs():
    vols = Sandbox.list_volumes(client=FakeEFS())
    assert [v.id for v in vols] == ["fs-123"]


def test_volume_mounts_rejected_on_runtime():
    # Runtime mounts are runtime-level settings (deploy_runtime), not per sandbox.
    with pytest.raises(NotSupportedError):
        Sandbox(
            backend="agentcore-runtime",
            template="arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/demo",
            volume_mounts=[VolumeMount("fs-123", "/mnt/data")],
        )


def test_code_interpreter_mount_needs_access_point():
    with pytest.raises(InvalidArgumentException):
        Sandbox(
            backend="agentcore-ci",
            volume_mounts=[VolumeMount("fs-123", "/mnt/data")],
            client=FakeCIClient(),
        )


def _health_http(mounts):
    class _Resp:
        def json(self):
            return {"ok": True, "mounts": mounts}

    return lambda *a, **k: type("H", (), {"get": lambda s, p, **k: _Resp()})()


def test_volume_mounts_go_into_run_hook_payload(monkeypatch):
    monkeypatch.setattr(
        microvm_mod,
        "MicroVMHttpClient",
        _health_http([{"mount_path": "/data", "ok": True, "error": None}]),
    )
    client = FakeMV()
    Sandbox(
        backend="microvm",
        template=IMAGE,
        region_name="us-west-2",
        client=client,
        volume_mounts=[VolumeMount("fs-123", "/data", subpath="team")],
    )
    payload = json.loads(client.run_params["runHookPayload"])
    assert payload["mounts"][0] == {
        "file_system_id": "fs-123",
        "mount_path": "/data",
        "subpath": "team",
        "region": "us-west-2",
    }


def test_run_hook_tolerates_mount_payload(monkeypatch):
    pytest.importorskip("fastapi")
    import subprocess

    from fastapi.testclient import TestClient

    from raitbox.agent_server import server
    from raitbox.agent_server.server import app

    # Hermetic: never run a real `mount`; emulate an unprivileged VM.
    monkeypatch.setattr(
        server.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 32, "", "mount: /mnt/x: permission denied."),
    )
    monkeypatch.setattr(server.Path, "mkdir", lambda *a, **k: None)

    r = TestClient(app).post(
        "/aws/lambda-microvms/runtime/v1/run",
        json={
            "microvmId": "mv-x",
            "runHookPayload": json.dumps(
                {
                    "mounts": [
                        {"file_system_id": "fs-9", "mount_path": "/mnt/x", "region": "us-west-2"}
                    ]
                }
            ),
        },
    )
    assert r.json()["status"] == "running"  # a failed mount never fails the hook...
    import time

    for _ in range(200):  # mounts run in the background; wait for the outcome
        mounts = TestClient(app).get("/health").json()["mounts"]
        if not mounts[0]["pending"]:
            break
        time.sleep(0.01)
    assert mounts[0]["mount_path"] == "/mnt/x"
    assert mounts[0]["ok"] is False and mounts[0]["error"]  # ...but is reported


@pytest.mark.parametrize(
    "mounts",
    [
        [{"mount_path": "/data", "ok": False, "error": "mount: /data: permission denied."}],
        None,  # an older agent server that doesn't report mounts
        [],  # fewer reports than requested mounts
    ],
)
def test_failed_mount_terminates_and_raises(monkeypatch, mounts):
    from raitbox.core.errors import SandboxException

    monkeypatch.setattr(microvm_mod, "MicroVMHttpClient", _health_http(mounts))
    client = FakeMV()
    with pytest.raises(SandboxException, match="volume mount failed"):
        Sandbox(
            backend="microvm",
            template=IMAGE,
            client=client,
            volume_mounts=[VolumeMount("fs-123", "/data")],
        )
    assert client.terminated == ["mv-1"]  # never hand back a VM without its volume


def test_mount_region_defaults_to_client_region(monkeypatch):
    monkeypatch.setattr(
        microvm_mod, "MicroVMHttpClient", _health_http([{"mount_path": "/d", "ok": True}])
    )
    client = FakeMV()
    Sandbox(
        backend="microvm", template=IMAGE, client=client, volume_mounts=[VolumeMount("fs-1", "/d")]
    )
    assert json.loads(client.run_params["runHookPayload"])["mounts"][0]["region"] == "eu-west-1"


def _seq_health_http(reports):
    """Each /health call returns the next mounts report (the last one repeats)."""
    calls = {"n": 0}

    class _Resp:
        def json(self):
            i = min(calls["n"], len(reports) - 1)
            calls["n"] += 1
            return {"ok": True, "mounts": reports[i]}

    return lambda *a, **k: type("H", (), {"get": lambda s, p, **k: _Resp()})(), calls


def test_client_waits_for_a_pending_mount(monkeypatch):
    monkeypatch.setattr(microvm_mod.time, "sleep", lambda s: None)
    pending = [{"mount_path": "/data", "pending": True, "ok": False, "error": None}]
    done = [{"mount_path": "/data", "pending": False, "ok": True, "error": None}]
    factory, calls = _seq_health_http([pending, pending, done])
    monkeypatch.setattr(microvm_mod, "MicroVMHttpClient", factory)
    client = FakeMV()
    Sandbox(
        backend="microvm",
        template=IMAGE,
        client=client,
        volume_mounts=[VolumeMount("fs-1", "/data")],
    )
    assert client.terminated == []
    assert calls["n"] >= 3


def test_mount_still_pending_at_deadline_fails(monkeypatch):
    from raitbox.core.errors import SandboxException

    clock = {"t": 0.0}
    monkeypatch.setattr(microvm_mod.time, "time", lambda: clock["t"])
    monkeypatch.setattr(microvm_mod.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    pending = [{"mount_path": "/data", "pending": True, "ok": False, "error": None}]
    factory, _ = _seq_health_http([pending])
    monkeypatch.setattr(microvm_mod, "MicroVMHttpClient", factory)
    client = FakeMV()
    with pytest.raises(SandboxException, match="still mounting"):
        Sandbox(
            backend="microvm",
            template=IMAGE,
            client=client,
            ready_timeout=5,
            volume_mounts=[VolumeMount("fs-1", "/data")],
        )
    assert client.terminated == ["mv-1"]


def test_dead_state_reports_the_service_reason(monkeypatch):
    from raitbox.core.errors import SandboxException

    class DeadMV(FakeMV):
        def get_microvm(self, **kw):
            return {"state": "TERMINATED", "stateReason": "Run lifecycle hook timed out."}

    with pytest.raises(SandboxException, match="Run lifecycle hook timed out"):
        Sandbox(backend="microvm", template=IMAGE, client=DeadMV())
