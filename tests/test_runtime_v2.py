"""AgentCore Runtime V2: session endpoints, deploy_runtime, runtime server."""

from __future__ import annotations

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from raitbox import InvalidArgumentException, NotSupportedError, Sandbox, VolumeMount
from raitbox.agent_server import runtime_server
from raitbox.backends._sigv4 import make_signer
from raitbox.backends.agentcore_runtime import AgentCoreRuntimeBackend
from raitbox.tooling import deploy_runtime as dr
from tests.test_agentcore_runtime import RUNTIME_ARN, FakeRuntimeClient

SESSION_URL = "https://abc123.runtime-sessions.bedrock-agentcore.us-west-2.amazonaws.com"


class EndpointClient(FakeRuntimeClient):
    """Returns the session-endpoint URL header, like a runtime with allowedPorts."""

    def __init__(self, url: str | None = SESSION_URL) -> None:
        super().__init__()
        self.url = url

    def invoke_agent_runtime_command(self, **kw: Any):
        resp = super().invoke_agent_runtime_command(**kw)
        headers = {"x-amzn-bedrock-agentcore-runtime-session-endpoint-url": self.url}
        resp["ResponseMetadata"] = {"HTTPHeaders": headers if self.url else {}}
        return resp


def _sandbox(client: FakeRuntimeClient) -> Sandbox:
    backend = AgentCoreRuntimeBackend.open(
        template=RUNTIME_ARN,
        timeout=300,
        envs=None,
        metadata=None,
        region_name="us-west-2",
        profile_name=None,
        client=client,
    )
    return Sandbox(_backend=backend)


def test_get_host_selects_port_by_hostname_prefix():
    sbx = _sandbox(EndpointClient())
    host = sbx.get_host(8081)
    assert host == "8081--abc123.runtime-sessions.bedrock-agentcore.us-west-2.amazonaws.com"


def test_preview_link_is_sigv4_signed():
    from botocore.credentials import Credentials

    sbx = _sandbox(EndpointClient())
    sbx._backend._signer = make_signer(lambda: Credentials("AKIDEXAMPLE", "secret"), "us-west-2")
    link = sbx.get_preview_link(8081)
    assert link.url.startswith("https://8081--abc123.")
    headers = link.headers
    assert headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/us-west-2/bedrock-agentcore/aws4_request" in headers["Authorization"]
    assert headers["Content-Length"] == "0"
    assert "X-aws-proxy-auth" not in headers
    post = link.sign_request("POST", link.url + "api/tasks", has_body=True)
    assert "Content-Length" not in post
    assert post["Authorization"] != headers["Authorization"]


def test_no_allowed_ports_raises_actionable_error():
    sbx = _sandbox(EndpointClient(url=None))
    with pytest.raises(NotSupportedError, match="allowedPorts"):
        sbx.get_host(8080)


def test_signer_without_credentials_fails_closed():
    from raitbox.core.errors import AuthenticationException

    sign = make_signer(lambda: None, "us-west-2")
    with pytest.raises(AuthenticationException):
        sign("GET", "https://x.example/", None, False)


# -- deploy_runtime -----------------------------------------------------------

BASE = {
    "name": "raitbox_sbx",
    "container_uri": "123.dkr.ecr.us-west-2.amazonaws.com/raitbox-runtime:latest",
    "role_arn": "arn:aws:iam::123456789012:role/raitbox-runtime",
}


def test_defaults_are_v2_session_storage_iam_auth():
    p = dr.runtime_params(**BASE)
    assert p["platformVersion"] == "V2"
    assert p["filesystemConfigurations"] == [{"sessionStorage": {"mountPath": "/mnt/workspace"}}]
    assert p["cpuConfigurations"] == [{"architecture": "ARM64"}]
    assert "authorizerConfiguration" not in p  # IAM/SigV4 inbound auth
    assert "allowedPorts" not in p  # no session endpoints unless asked


def test_full_microvm_options():
    p = dr.runtime_params(
        **BASE,
        architecture="X86_64",
        allowed_ports=[8080, (8081, 8086), 10000],
        s3_bucket="my-bucket",
        volume_mounts=[VolumeMount("fs-arn", "/mnt/efs", kind="efs", access_point="ap-arn")],
        warmup_path="/warmup",
        minimum_memory_mib=2048,
        idle_timeout=900,
        max_lifetime=28800,
    )
    assert p["allowedPorts"] == [
        {"port": 8080},
        {"portRange": {"from": 8081, "to": 8086}},
        {"port": 10000},
    ]
    assert {
        "s3BucketMount": {
            "bucket": "my-bucket",
            "prefix": "raitbox/{runtimeSessionId}/",
            "mountPath": "/mnt/s3",
        }
    } in p["filesystemConfigurations"]
    assert {"efsAccessPoint": {"accessPointArn": "ap-arn", "mountPath": "/mnt/efs"}} in p[
        "filesystemConfigurations"
    ]
    assert p["resourceConfigurations"] == [{"minimumMemoryInMiB": 2048}]
    assert p["hooksConfiguration"]["build"]["warmup"]["action"]["httpPost"]["path"] == "/warmup"
    assert p["lifecycleConfiguration"] == {"idleRuntimeSessionTimeout": 900, "maxLifetime": 28800}
    assert p["cpuConfigurations"] == [{"architecture": "X86_64"}]


@pytest.mark.parametrize(
    "ports",
    [
        [7999],
        [12001],
        [8443],
        [(8440, 8450)],
        [8080, (8079, 8085)],
        [8000, 8001, 8002, 8003, 8004, 8005],
    ],
)
def test_allowed_ports_validation(ports):
    with pytest.raises(InvalidArgumentException):
        dr.allowed_ports_config(ports)


def test_instances_options():
    p = dr.runtime_params(
        **BASE,
        capacity_provider_arn="arn:aws:bedrock-agentcore:us-west-2:123:capacity-provider/cp",
        privileged=True,
        capacity_provider_volumes={"work": "/mnt/work"},
        max_lifetime=14 * 24 * 3600,
    )
    assert "platformVersion" not in p  # Instances are not on V2
    assert p["capacityProviderConfiguration"]["operatingSystemConfiguration"] == {
        "linux": {"privilegeMode": "PRIVILEGED"}
    }
    assert p["filesystemConfigurations"] == [
        {"capacityProviderVolume": {"volumeName": "work", "mountPath": "/mnt/work"}}
    ]


@pytest.mark.parametrize(
    "bad",
    [
        {"capacity_provider_arn": "cp", "platform_version": "V2"},
        {"capacity_provider_arn": "cp", "allowed_ports": [8080]},
        {"capacity_provider_arn": "cp", "s3_bucket": "b"},
        {"privileged": True},
        {"platform_version": "V1", "s3_bucket": "b"},
        {"max_lifetime": 9 * 3600},  # > 8 h on microVMs
        {"architecture": "MIPS"},
        {"network_mode": "VPC"},  # needs subnets + security groups
        {"session_storage_path": "/m"},  # mount path too short
    ],
)
def test_invalid_combinations(bad):
    with pytest.raises(InvalidArgumentException):
        dr.runtime_params(**{**BASE, **bad})


def test_deploy_runtime_waits_for_ready():
    class FakeControl:
        def __init__(self) -> None:
            self.statuses = ["CREATING", "READY"]
            self.params: dict[str, Any] = {}

        def create_agent_runtime(self, **kw: Any):
            self.params = kw
            return {"agentRuntimeArn": RUNTIME_ARN, "agentRuntimeId": "demo"}

        def get_agent_runtime(self, **kw: Any):
            return {"status": self.statuses.pop(0)}

    ctl = FakeControl()
    assert dr.deploy_runtime(client=ctl, poll_interval=0, **BASE) == RUNTIME_ARN
    assert ctl.params["platformVersion"] == "V2"


def test_write_build_context(tmp_path: Path):
    out = dr.write_build_context(tmp_path / "ctx")
    dockerfile = (out / "Dockerfile").read_text()
    assert "openssl-snapsafe-libs" in dockerfile
    assert (out / "runtime_server.py").exists()


# -- runtime contract server --------------------------------------------------


def test_runtime_server_contract():
    server = ThreadingHTTPServer(("127.0.0.1", 0), runtime_server._Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/ping") as r:
            assert json.load(r) == {"status": "Healthy"}
        req = urllib.request.Request(base + "/invocations", data=b"{}", method="POST")
        with urllib.request.urlopen(req) as r:
            assert "InvokeAgentRuntimeCommand" in json.load(r)["message"]
    finally:
        server.shutdown()


def test_runtime_server_defaults_to_loopback(monkeypatch):
    seen: dict[str, Any] = {}

    class _Srv:
        def __init__(self, addr, handler):
            seen["addr"] = addr

        def serve_forever(self):
            return None

    monkeypatch.setattr(runtime_server, "ThreadingHTTPServer", _Srv)
    runtime_server.main([])
    assert seen["addr"] == ("127.0.0.1", 8080)
