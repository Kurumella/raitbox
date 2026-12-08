"""Declarative Image builder + snapshot registry."""

from __future__ import annotations

import sys
from typing import Any

import pytest

from raitbox.tooling import build_image as bi
from raitbox.tooling.image import Image


def test_image_fluent_steps_order_and_quoting():
    img = (
        Image.al2023()
        .dnf_install("git", "ripgrep")
        .pip_install("pandas", "numpy==2.0")
        .run_commands("useradd -m sandbox")
        .env("LANG", "C.UTF-8")
        .workdir("/workspace")
        .copy("./local", "/opt/app")
    )
    lines = img.dockerfile_lines()
    assert lines == [
        "RUN dnf install -y git ripgrep && dnf clean all",
        "RUN python3 -m pip install --no-cache-dir pandas numpy==2.0",
        "RUN useradd -m sandbox",
        "ENV LANG=C.UTF-8",
        "WORKDIR /workspace",
        "COPY ./local /opt/app",
    ]


def test_render_dockerfile_injects_at_marker():
    img = Image().pip_install("requests")
    rendered = bi._render_dockerfile(img)
    assert "RUN python3 -m pip install --no-cache-dir requests" in rendered
    # Injected before the server entrypoint, after the base setup.
    assert rendered.index("pip install --no-cache-dir requests") < rendered.index("CMD [")
    # Base contract is preserved.
    assert "uvicorn" in rendered and "EXPOSE 8080" in rendered


def test_render_dockerfile_no_image_is_untouched():
    base = bi._render_dockerfile(None)
    assert bi._CUSTOM_LAYER_MARKER in base  # marker stays; nothing injected


def test_zip_includes_rendered_dockerfile():
    import io
    import zipfile

    data = bi._zip_agent_server(Image().dnf_install("htop"))
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = set(zf.namelist())
        assert {"Dockerfile", "requirements.txt", "server.py"} <= names
        assert "htop" in zf.read("Dockerfile").decode()


class FakeMV:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    def list_microvm_images(self, **kw: Any):
        if kw.get("nextToken") == "p2":
            return {"items": [{"imageArn": "arn:b", "name": "b", "state": "CREATED"}]}
        return {
            "items": [{"imageArn": "arn:a", "name": "a", "state": "CREATED"}],
            "nextToken": "p2",
        }

    def delete_microvm_image(self, imageIdentifier: str):
        self.deleted.append(imageIdentifier)


def test_list_images_paginates():
    imgs = bi.list_images(client=FakeMV())
    assert [i["arn"] for i in imgs] == ["arn:a", "arn:b"]
    assert imgs[0] == {"name": "a", "arn": "arn:a", "state": "CREATED", "latest_version": None}


def test_delete_image():
    mv = FakeMV()
    bi.delete_image("arn:a", client=mv)
    assert mv.deleted == ["arn:a"]


def test_cli_passes_egress_connectors(monkeypatch):
    captured = {}

    def fake_build(**kwargs):
        captured.update(kwargs)
        return "arn:built"

    monkeypatch.setattr(bi, "build_image", fake_build)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build_image",
            "--name",
            "img",
            "--code-bucket",
            "b",
            "--build-role-arn",
            "arn:role",
            "--egress-connector",
            "arn:egr:1",
            "--egress-connector",
            "arn:egr:2",
        ],
    )
    bi.main()
    assert captured["egress_connectors"] == ["arn:egr:1", "arn:egr:2"]
    assert captured["name"] == "img"


def test_cli_egress_defaults_to_none(monkeypatch):
    captured = {}
    monkeypatch.setattr(bi, "build_image", lambda **k: captured.update(k) or "arn")
    monkeypatch.setattr(
        sys,
        "argv",
        ["build_image", "--name", "i", "--code-bucket", "b", "--build-role-arn", "r"],
    )
    bi.main()
    assert captured["egress_connectors"] is None


class FakeBuildMV:
    """Records create/update calls; builds finish immediately."""

    def __init__(self) -> None:
        self.created: dict[str, Any] = {}
        self.updated: dict[str, Any] = {}

    def create_microvm_image(self, **kw: Any):
        self.created = kw
        return {"imageArn": "arn:img"}

    def update_microvm_image(self, **kw: Any):
        self.updated = kw
        return {"imageArn": kw["imageIdentifier"], "imageVersion": "2"}

    def get_microvm_image(self, **kw: Any):
        return {"state": "UPDATED" if self.updated else "CREATED"}

    def get_microvm_image_version(self, **kw: Any):
        self.version_polls = getattr(self, "version_polls", 0) + 1
        return {"state": "IN_PROGRESS" if self.version_polls < 2 else "SUCCESSFUL"}


class _FakeSession:
    def __init__(self, mv: FakeBuildMV) -> None:
        self.mv = mv
        self.region_name = "us-east-1"

    def client(self, name: str):
        if name == "s3":

            class _S3:
                def put_object(self, **kw: Any):
                    return {}

            return _S3()
        return self.mv


def _build(monkeypatch, **kw: Any) -> FakeBuildMV:
    mv = FakeBuildMV()
    monkeypatch.setattr(bi.boto3, "Session", lambda **_: _FakeSession(mv))
    bi.build_image(name="img", code_bucket="b", build_role_arn="arn:role", poll_interval=0, **kw)
    return mv


def test_build_sets_architecture_and_memory(monkeypatch):
    mv = _build(monkeypatch, architecture="X86_64", minimum_memory_mib=4096, base_image_version="7")
    assert mv.created["cpuConfigurations"] == [{"architecture": "X86_64"}]
    assert mv.created["resources"] == [{"minimumMemoryInMiB": 4096}]
    assert mv.created["baseImageVersion"] == "7"


def test_build_accepts_agentcore_arm64_spelling(monkeypatch):
    mv = _build(monkeypatch, architecture="ARM64")
    assert mv.created["cpuConfigurations"] == [{"architecture": "ARM_64"}]


def test_build_with_image_arn_creates_new_version(monkeypatch):
    mv = _build(monkeypatch, image_arn="arn:existing")
    assert mv.created == {}
    assert mv.updated["imageIdentifier"] == "arn:existing"
    assert "name" not in mv.updated  # name is fixed at creation


class FakeVersionsMV:
    def list_microvm_image_versions(self, **kw: Any):
        assert kw["imageIdentifier"] == "arn:img"
        if kw.get("nextToken"):
            return {"items": [{"imageVersion": "2", "state": "SUCCESSFUL", "status": "ACTIVE"}]}
        return {
            "items": [{"imageVersion": "1", "state": "SUCCESSFUL", "status": "INACTIVE"}],
            "nextToken": "t",
        }

    def list_managed_microvm_images(self, **kw: Any):
        return {"items": [{"imageArn": "arn:aws:lambda:us-east-1:aws:microvm-image:al2023-1"}]}

    def list_managed_microvm_image_versions(self, **kw: Any):
        return {
            "items": [
                {
                    "imageVersion": "5",
                    "status": "AVAILABLE",
                    "supportedCpuConfigurations": [
                        {"architecture": "ARM_64"},
                        {"architecture": "X86_64"},
                    ],
                }
            ]
        }


def test_list_image_versions_paginates():
    versions = bi.list_image_versions("arn:img", client=FakeVersionsMV())
    assert [(v["version"], v["status"]) for v in versions] == [("1", "INACTIVE"), ("2", "ACTIVE")]


def test_list_managed_images_and_versions():
    mv = FakeVersionsMV()
    (base,) = bi.list_managed_images(client=mv)
    assert base.endswith(":microvm-image:al2023-1")
    assert bi.list_managed_image_versions(base, client=mv) == [
        {"version": "5", "status": "AVAILABLE", "architectures": ["ARM_64", "X86_64"]}
    ]


def test_cli_requires_build_args_unless_listing(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["build_image", "--name", "i"])
    with pytest.raises(SystemExit):
        bi.main()


def test_rebuild_waits_for_the_new_version(monkeypatch):
    mv = _build(monkeypatch, image_arn="arn:existing")
    # Image-level state already says UPDATED; the version is polled until SUCCESSFUL.
    assert mv.version_polls == 2


def test_rebuild_raises_when_version_fails(monkeypatch):
    mv = FakeBuildMV()
    mv.get_microvm_image_version = lambda **kw: {"state": "FAILED", "stateReason": "dnf error"}
    monkeypatch.setattr(bi.boto3, "Session", lambda **_: _FakeSession(mv))
    with pytest.raises(RuntimeError, match="dnf error"):
        bi.build_image(
            name="i", code_bucket="b", build_role_arn="r", image_arn="arn:x", poll_interval=0
        )


def test_build_sets_os_capabilities(monkeypatch):
    mv = _build(monkeypatch, os_capabilities=["ALL"])
    assert mv.created["additionalOsCapabilities"] == ["ALL"]
    assert "additionalOsCapabilities" not in _build(monkeypatch).created
