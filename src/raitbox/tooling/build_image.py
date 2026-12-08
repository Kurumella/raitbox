"""Build a Lambda MicroVM image containing the RaitBox agent server.

Zips the ``agent_server`` directory (Dockerfile + app), uploads it to S3, calls
``create_microvm_image``, and polls the image version build until it is
``SUCCESSFUL``. The resulting image ARN is what you pass as ``template=`` to
``Sandbox.create(backend="microvm", template=...)``.

Usage::

    python -m raitbox.tooling.build_image \\
        --name raitbox-sandbox \\
        --code-bucket my-build-bucket \\
        --build-role-arn arn:aws:iam::<acct>:role/raitbox-build-role \\
        --region us-east-1

Add ``--egress-connector <ARN>`` (repeatable) when the image's build steps fetch
from the internet (dnf/pip/EPEL).

Image versions: pass ``image_arn=`` (``--image-arn``) to rebuild an existing image
as a new *version* (``update_microvm_image``) instead of creating a new image.
Sandboxes use the latest active version unless you pin one with
``Sandbox.create(..., template_version="<version>")``. ``list_image_versions``
lists them. ``list_managed_images`` / ``list_managed_image_versions`` show the
AWS-managed base images (and which CPU architectures each version supports).
"""

from __future__ import annotations

import argparse
import io
import time
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import boto3

if TYPE_CHECKING:
    from .image import Image

_AGENT_SERVER_DIR = Path(__file__).resolve().parent.parent / "agent_server"
# Image `state` values (from the lambda-microvms service model).
_SUCCESS_STATES = {"CREATED", "UPDATED"}
_FAILED_STATES = {"CREATE_FAILED", "UPDATE_FAILED"}
_APP_PORT = 8080
_CUSTOM_LAYER_MARKER = "# >>> raitbox custom layers <<<"
# lambda-microvms spells the architectures ARM_64 / X86_64; accept AgentCore's
# ARM64 spelling too so one value works across backends.
_ARCHITECTURES = {"ARM64": "ARM_64", "ARM_64": "ARM_64", "X86_64": "X86_64"}


def _render_dockerfile(image: Image | None) -> str:
    """The base agent-server Dockerfile with any declarative steps injected."""
    text = (_AGENT_SERVER_DIR / "Dockerfile").read_text()
    if image is None:
        return text
    steps = image.dockerfile_lines()
    if not steps:
        return text
    injected = _CUSTOM_LAYER_MARKER + "\n" + "\n".join(steps)
    return text.replace(_CUSTOM_LAYER_MARKER, injected, 1)


def _zip_agent_server(image: Image | None = None) -> bytes:
    """Zip the agent-server build context (Dockerfile at the archive root)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Dockerfile", _render_dockerfile(image))
        for name in ("requirements.txt", "server.py"):
            zf.write(_AGENT_SERVER_DIR / name, arcname=name)
    return buf.getvalue()


def build_image(
    *,
    name: str,
    code_bucket: str,
    build_role_arn: str,
    region: str | None = None,
    profile: str | None = None,
    base_image_arn: str | None = None,
    code_key: str | None = None,
    ready_timeout_seconds: int = 300,
    egress_connectors: list[str] | None = None,
    image: Image | None = None,
    poll_interval: float = 10,
    poll_deadline: float = 1800,
    image_arn: str | None = None,
    base_image_version: str | None = None,
    architecture: str | None = None,
    minimum_memory_mib: int | None = None,
    os_capabilities: list[str] | None = None,
) -> str:
    """Build the image and return its ARN once the version is SUCCESSFUL.

    Pass a declarative :class:`~raitbox.tooling.image.Image` as ``image=`` to
    bake extra packages/commands into the sandbox on top of the agent server.
    ``image_arn=`` builds a new version of an existing image. ``architecture``
    (``ARM64``/``X86_64``) and ``minimum_memory_mib`` (baseline memory; MicroVMs
    can burst to 4x) set the VM shape. ``os_capabilities=["ALL"]`` grants the
    sandbox extra OS capabilities, such as the mount privilege that in-VM EFS
    volumes need (the only value the service accepts today is ``"ALL"``).
    """
    session = boto3.Session(profile_name=profile, region_name=region)
    resolved_region = session.region_name or region
    s3 = session.client("s3")
    mv = session.client("lambda-microvms")

    key = code_key or f"raitbox/{name}.zip"
    s3.put_object(Bucket=code_bucket, Key=key, Body=_zip_agent_server(image))
    code_uri = f"s3://{code_bucket}/{key}"

    base = base_image_arn or f"arn:aws:lambda:{resolved_region}:aws:microvm-image:al2023-1"

    params: dict[str, Any] = {
        "name": name,
        "codeArtifact": {"uri": code_uri},
        "baseImageArn": base,
        "buildRoleArn": build_role_arn,
        # Hooks the agent server implements; ports/timeouts per the service model.
        "hooks": {
            "port": _APP_PORT,
            "microvmImageHooks": {
                "ready": "ENABLED",
                "readyTimeoutInSeconds": ready_timeout_seconds,
            },
            "microvmHooks": {
                "run": "ENABLED",
                "resume": "ENABLED",
                "suspend": "ENABLED",
                "terminate": "ENABLED",
            },
        },
    }
    # The build runs the Dockerfile (dnf/pip), which needs egress to the internet.
    if egress_connectors:
        params["egressNetworkConnectors"] = egress_connectors
    if base_image_version:
        params["baseImageVersion"] = base_image_version
    if architecture:
        arch = _ARCHITECTURES.get(architecture.upper())
        if arch is None:
            raise ValueError("architecture must be 'ARM64' or 'X86_64'")
        params["cpuConfigurations"] = [{"architecture": arch}]
    if minimum_memory_mib:
        params["resources"] = [{"minimumMemoryInMiB": minimum_memory_mib}]
    if os_capabilities:
        params["additionalOsCapabilities"] = list(os_capabilities)
    if image_arn:
        # A new version of an existing image; name is fixed at creation.
        params.pop("name")
        resp = mv.update_microvm_image(imageIdentifier=image_arn, **params)
    else:
        resp = mv.create_microvm_image(**params)
    built_arn = resp["imageArn"]
    _wait_build(mv, built_arn, poll_interval, poll_deadline, version=resp.get("imageVersion"))
    return built_arn


def _wait_build(
    mv: Any, image_arn: str, interval: float, deadline: float, version: str | None = None
) -> None:
    end = time.time() + deadline
    if version:
        # Poll the version this call started: on a rebuild, the image-level state
        # can still show the previous build's CREATED/UPDATED.
        while time.time() < end:
            info = mv.get_microvm_image_version(imageIdentifier=image_arn, imageVersion=version)
            state = info.get("state")
            if state == "SUCCESSFUL":
                return
            if state in ("FAILED", "DELETING", "DELETED", "DELETE_FAILED"):
                raise RuntimeError(
                    f"MicroVM image {image_arn} version {version} {state}: "
                    f"{info.get('stateReason', 'unknown')}"
                )
            time.sleep(interval)
        raise TimeoutError(f"MicroVM image {image_arn} version {version} did not finish in time")
    while time.time() < end:
        info = mv.get_microvm_image(imageIdentifier=image_arn)
        state = info.get("state")
        if state in _SUCCESS_STATES:
            return
        if state in _FAILED_STATES:
            reason = info.get("latestFailedImageVersion")
            raise RuntimeError(f"MicroVM image build FAILED for {image_arn} ({state}): {reason}")
        time.sleep(interval)
    raise TimeoutError(f"MicroVM image {image_arn} did not finish building in time")


def list_images(
    *,
    region: str | None = None,
    profile: str | None = None,
    client: Any = None,
) -> list[dict[str, Any]]:
    """List built MicroVM images (a snapshot registry) as ``{name, arn, state}``."""
    if client is None:
        client = boto3.Session(profile_name=profile, region_name=region).client("lambda-microvms")
    out: list[dict[str, Any]] = []
    next_token: str | None = None
    while True:
        params = {"nextToken": next_token} if next_token else {}
        resp = client.list_microvm_images(**params)
        for img in resp.get("items", []):
            out.append(
                {
                    "name": img.get("name"),
                    "arn": img.get("imageArn"),
                    "state": img.get("state"),
                    "latest_version": img.get("latestActiveImageVersion"),
                }
            )
        next_token = resp.get("nextToken")
        if not next_token:
            return out


def _paginate(call: Any, **params: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    while True:
        resp = call(**params)
        items.extend(resp.get("items", []))
        token = resp.get("nextToken")
        if not token:
            return items
        params["nextToken"] = token


def _client(client: Any, region: str | None, profile: str | None) -> Any:
    if client is not None:
        return client
    return boto3.Session(profile_name=profile, region_name=region).client("lambda-microvms")


def list_image_versions(
    image_arn: str,
    *,
    region: str | None = None,
    profile: str | None = None,
    client: Any = None,
) -> list[dict[str, Any]]:
    """Versions of one of your images as ``{version, state, status, created_at}``."""
    mv = _client(client, region, profile)
    return [
        {
            "version": v.get("imageVersion"),
            "state": v.get("state"),
            "status": v.get("status"),
            "created_at": v.get("createdAt"),
        }
        for v in _paginate(mv.list_microvm_image_versions, imageIdentifier=image_arn)
    ]


def list_managed_images(
    *, region: str | None = None, profile: str | None = None, client: Any = None
) -> list[str]:
    """ARNs of the AWS-managed base images usable as ``base_image_arn``."""
    mv = _client(client, region, profile)
    return [i["imageArn"] for i in _paginate(mv.list_managed_microvm_images)]


def list_managed_image_versions(
    base_image_arn: str,
    *,
    region: str | None = None,
    profile: str | None = None,
    client: Any = None,
) -> list[dict[str, Any]]:
    """Versions of a managed base image: ``{version, status, architectures}``."""
    mv = _client(client, region, profile)
    return [
        {
            "version": v.get("imageVersion"),
            "status": v.get("status"),
            "architectures": [c["architecture"] for c in v.get("supportedCpuConfigurations") or []],
        }
        for v in _paginate(mv.list_managed_microvm_image_versions, imageIdentifier=base_image_arn)
    ]


def delete_image(
    image_arn: str,
    *,
    region: str | None = None,
    profile: str | None = None,
    client: Any = None,
) -> None:
    """Delete a built MicroVM image by ARN (registry cleanup)."""
    if client is None:
        client = boto3.Session(profile_name=profile, region_name=region).client("lambda-microvms")
    client.delete_microvm_image(imageIdentifier=image_arn)


def main() -> None:
    p = argparse.ArgumentParser(description="Build an RaitBox MicroVM image")
    p.add_argument("--name")
    p.add_argument("--code-bucket")
    p.add_argument("--build-role-arn")
    p.add_argument("--region")
    p.add_argument("--profile")
    p.add_argument("--base-image-arn")
    p.add_argument("--base-image-version")
    p.add_argument("--image-arn", help="build a new version of this existing image")
    p.add_argument("--architecture", choices=["ARM64", "X86_64"])
    p.add_argument("--minimum-memory-mib", type=int)
    p.add_argument(
        "--os-capability",
        action="append",
        dest="os_capabilities",
        help="extra OS capability for the sandbox (repeatable; e.g. ALL for EFS mounts)",
    )
    p.add_argument(
        "--list-managed",
        action="store_true",
        help="list AWS-managed base images (and their versions) and exit",
    )
    p.add_argument(
        "--egress-connector",
        action="append",
        dest="egress_connectors",
        metavar="ARN",
        help="Network connector ARN giving the build internet access (repeatable). "
        "Needed when the Dockerfile fetches from the internet (dnf/pip/EPEL); e.g. "
        "arn:aws:lambda:<region>:aws:network-connector:aws-network-connector:INTERNET_EGRESS",
    )
    args = p.parse_args()
    if args.list_managed:
        for base in list_managed_images(region=args.region, profile=args.profile):
            print(base)
            for v in list_managed_image_versions(base, region=args.region, profile=args.profile):
                print(f"  {v['version']}  {v['status']}  {','.join(v['architectures'])}")
        return
    missing = [f for f in ("name", "code_bucket", "build_role_arn") if not getattr(args, f)]
    if missing:
        p.error("required: " + ", ".join("--" + f.replace("_", "-") for f in missing))
    arn = build_image(
        name=args.name,
        code_bucket=args.code_bucket,
        build_role_arn=args.build_role_arn,
        region=args.region,
        profile=args.profile,
        base_image_arn=args.base_image_arn,
        egress_connectors=args.egress_connectors,
        image_arn=args.image_arn,
        base_image_version=args.base_image_version,
        architecture=args.architecture,
        minimum_memory_mib=args.minimum_memory_mib,
        os_capabilities=args.os_capabilities,
    )
    print(arn)


if __name__ == "__main__":
    main()
