"""Code Interpreter mounts/certificates, custom interpreters, Browser backend."""

from __future__ import annotations

import base64
from typing import Any

import pytest

from raitbox import InvalidArgumentException, NotSupportedError, Sandbox, VolumeMount
from raitbox.tooling import code_interpreter as ci_tool
from tests.conftest import FakeCIClient

EFS = VolumeMount(
    "arn:aws:elasticfilesystem:us-west-2:123:file-system/fs-1",
    "/mnt/data",
    kind="efs",
    access_point="arn:aws:elasticfilesystem:us-west-2:123:access-point/fsap-1",
)
S3F = VolumeMount("arn:fs-s3", "/mnt/s3files", kind="s3files", access_point="arn:ap-s3")


class RecordingCI(FakeCIClient):
    def start_code_interpreter_session(self, **kw: Any):
        self.start_kwargs = kw
        return super().start_code_interpreter_session(**kw)


def test_ci_session_mounts_and_certificates():
    client = RecordingCI()
    Sandbox(
        backend="agentcore-ci",
        template="raitbox_vpc-abc",  # mounts need a custom VPC-mode interpreter
        client=client,
        volume_mounts=[EFS, S3F],
        certificates=["arn:aws:secretsmanager:us-west-2:123:secret:corp-ca"],
    )
    kw = client.start_kwargs
    assert kw["filesystemConfigurations"] == [
        {
            "efsConfiguration": {
                "fileSystemArn": EFS.volume_id,
                "accessPointArn": EFS.access_point,
                "mountPath": "/mnt/data",
            }
        },
        {
            "s3FilesConfiguration": {
                "fileSystemArn": "arn:fs-s3",
                "accessPointArn": "arn:ap-s3",
                "mountPath": "/mnt/s3files",
            }
        },
    ]
    assert kw["certificates"] == [
        {
            "location": {
                "secretsManager": {
                    "secretArn": "arn:aws:secretsmanager:us-west-2:123:secret:corp-ca"
                }
            }
        }
    ]


def test_ci_without_options_sends_no_extra_fields():
    client = RecordingCI()
    Sandbox(backend="agentcore-ci", client=client)
    assert "filesystemConfigurations" not in client.start_kwargs
    assert "certificates" not in client.start_kwargs


@pytest.mark.parametrize(
    "mount",
    [
        VolumeMount("fs", "/mnt/x", kind="nfs", access_point="ap"),
        VolumeMount("fs", "/mnt", kind="efs", access_point="ap"),  # path < 6 chars
        VolumeMount("fs", "/mnt/x", subpath="team", kind="efs", access_point="ap"),
    ],
)
def test_ci_rejects_bad_mounts(mount):
    with pytest.raises(InvalidArgumentException):
        Sandbox(backend="agentcore-ci", client=FakeCIClient(), volume_mounts=[mount])


class FakeCIControl:
    def __init__(self) -> None:
        self.statuses = ["CREATING", "READY"]
        self.params: dict[str, Any] = {}

    def create_code_interpreter(self, **kw: Any):
        self.params = kw
        return {"codeInterpreterId": "raitbox_ci-abc", "status": "CREATING"}

    def get_code_interpreter(self, **kw: Any):
        return {"status": self.statuses.pop(0)}


def test_create_code_interpreter_defaults_to_no_network():
    ctl = FakeCIControl()
    ci_id = ci_tool.create_code_interpreter(name="raitbox_ci", client=ctl, poll_interval=0)
    assert ci_id == "raitbox_ci-abc"
    assert ctl.params["networkConfiguration"] == {"networkMode": "SANDBOX"}


def test_create_code_interpreter_vpc_and_mounts():
    ctl = FakeCIControl()
    ci_tool.create_code_interpreter(
        name="raitbox_ci",
        network_mode="VPC",
        subnets=["subnet-1"],
        security_groups=["sg-1"],
        volume_mounts=[EFS],
        client=ctl,
        poll_interval=0,
    )
    assert ctl.params["networkConfiguration"]["vpcConfig"] == {
        "subnets": ["subnet-1"],
        "securityGroups": ["sg-1"],
    }
    assert "efsConfiguration" in ctl.params["filesystemConfigurations"][0]


@pytest.mark.parametrize(
    "bad",
    [{"network_mode": "OPEN"}, {"network_mode": "VPC"}, {"subnets": ["subnet-1"]}],
)
def test_create_code_interpreter_validation(bad):
    with pytest.raises(InvalidArgumentException):
        ci_tool.create_code_interpreter(name="x", client=FakeCIControl(), **bad)


# -- AgentCore Browser ---------------------------------------------------------


class FakeBrowserClient:
    def __init__(self) -> None:
        self.actions: list[dict[str, Any]] = []
        self.stopped: list[str] = []

    def start_browser_session(self, **kw: Any):
        self.start_kwargs = kw
        return {
            "browserIdentifier": kw["browserIdentifier"],
            "sessionId": "br-1",
            "streams": {
                "automationStream": {
                    "streamEndpoint": "wss://automation.example",
                    "streamStatus": "ENABLED",
                },
                "liveViewStream": {"streamEndpoint": "https://live.example"},
            },
        }

    def invoke_browser(self, **kw: Any):
        action = kw["action"]
        self.actions.append(action)
        (kind,) = action
        result: dict[str, Any] = {"status": "SUCCESS"}
        if kind == "screenshot":
            result["data"] = b"\x89PNG"
        return {"result": {kind: result}, "sessionId": kw["sessionId"]}

    def stop_browser_session(self, **kw: Any):
        self.stopped.append(kw["sessionId"])
        return {}


@pytest.fixture
def browser():
    client = FakeBrowserClient()
    sbx = Sandbox(backend="agentcore-browser", client=client, viewport=(1024, 768))
    return sbx, client


def test_browser_session_start(browser):
    sbx, client = browser
    assert sbx.sandbox_id == "br-1"
    assert client.start_kwargs["browserIdentifier"] == "aws.browser.v1"
    assert client.start_kwargs["viewPort"] == {"width": 1024, "height": 768}
    info = sbx.get_info()
    assert info.metadata["automation_stream_endpoint"] == "wss://automation.example"


def test_browser_computer_use_maps_to_invoke_browser(browser):
    sbx, client = browser
    cu = sbx.computer_use
    cu.mouse.move(10, 20)
    cu.mouse.click(button="right", double=True)  # clicks at the tracked cursor
    cu.mouse.scroll("down", amount=3)
    cu.keyboard.type("hello")
    cu.keyboard.press("Enter")
    cu.keyboard.hotkey("ctrl", "a")
    assert client.actions == [
        {"mouseMove": {"x": 10, "y": 20}},
        {"mouseClick": {"x": 10, "y": 20, "button": "RIGHT", "clickCount": 2}},
        {"mouseScroll": {"x": 10, "y": 20, "deltaX": 0, "deltaY": 300}},
        {"keyType": {"text": "hello"}},
        {"keyPress": {"key": "Enter"}},
        {"keyShortcut": {"keys": ["ctrl", "a"]}},
    ]
    assert cu.mouse.get_position() == {"x": 10, "y": 20}
    assert cu.display.get_info()["width"] == 1024


def test_browser_screenshot_returns_png_bytes(browser):
    sbx, _ = browser
    assert sbx.computer_use.screenshot.take() == b"\x89PNG"


def test_browser_failed_action_raises(browser):
    from raitbox.core.errors import SandboxException

    sbx, client = browser

    def failing(**kw: Any):
        return {"result": {"mouseMove": {"status": "FAILED", "error": "out of bounds"}}}

    client.invoke_browser = failing
    with pytest.raises(SandboxException, match="out of bounds"):
        sbx.computer_use.mouse.move(99999, 0)


def test_browser_has_no_shell_or_files(browser):
    sbx, _ = browser
    with pytest.raises(NotSupportedError):
        sbx.commands.run("ls")
    with pytest.raises(NotSupportedError):
        sbx.files.read("/etc/hosts")
    with pytest.raises(NotSupportedError):
        sbx.run_code("1")


def test_browser_kill_stops_session(browser):
    sbx, client = browser
    sbx.kill()
    assert client.stopped == ["br-1"]
    assert sbx.is_running() is False


def test_screenshot_accepts_base64_payload(browser):
    sbx, client = browser
    orig = client.invoke_browser

    def b64(**kw: Any):
        resp = orig(**kw)
        resp["result"]["screenshot"]["data"] = base64.b64encode(b"\x89PNG").decode()
        return resp

    client.invoke_browser = b64
    assert sbx.computer_use.screenshot.take() == b"\x89PNG"


def test_browser_kill_tolerates_expired_session(browser):
    from botocore.exceptions import ClientError

    sbx, client = browser

    def expired(**kw: Any):
        raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "StopBrowserSession")

    client.stop_browser_session = expired
    assert sbx.kill() is True
    assert sbx.is_running() is False


def test_ci_default_interpreter_rejects_mounts():
    # The default interpreter is no-network; the service only mounts in VPC mode.
    with pytest.raises(InvalidArgumentException, match="network_mode='VPC'"):
        Sandbox(backend="agentcore-ci", client=FakeCIClient(), volume_mounts=[EFS])


def test_create_code_interpreter_deletes_failed_interpreter():
    class Failing:
        def __init__(self) -> None:
            self.deleted: list[str] = []

        def create_code_interpreter(self, **kw: Any):
            return {"codeInterpreterId": "ci-bad"}

        def get_code_interpreter(self, **kw: Any):
            return {"status": "CREATE_FAILED", "failureReason": "unsupported AZ"}

        def delete_code_interpreter(self, **kw: Any):
            self.deleted.append(kw["codeInterpreterId"])

    client = Failing()
    with pytest.raises(RuntimeError, match="unsupported AZ"):
        ci_tool.create_code_interpreter(name="x", client=client, poll_interval=0)
    assert client.deleted == ["ci-bad"]


def test_create_code_interpreter_mounts_need_vpc():
    with pytest.raises(InvalidArgumentException, match="network_mode='VPC'"):
        ci_tool.create_code_interpreter(name="x", volume_mounts=[EFS], client=object())
