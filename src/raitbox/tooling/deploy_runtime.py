"""Deploy an AgentCore Runtime to use as an ``agentcore-runtime`` sandbox template.

``deploy_runtime`` calls ``CreateAgentRuntime`` with sandbox-friendly defaults
and returns the runtime ARN you pass as ``template=``:

* **Platform V2** (snapshot-based starts, about 2 s for any image size; images
  up to 10 GB) on microVM compute.
* **Session storage** at ``/mnt/workspace``, which persists across session
  stop and resume. This is what lets ``Sandbox.pause()`` and
  ``Sandbox.resume(id)`` keep files natively.
* **IAM (SigV4) inbound auth**: no authorizer is configured, so only IAM
  principals allowed ``bedrock-agentcore:InvokeAgentRuntime*`` can reach it.

Options for the newer Runtime features:

* ``allowed_ports``: session endpoints for ``get_host`` / ``get_preview_link``
  (ports 8000 to 12000, not 8443, at most 5 entries; microVM only).
* ``s3_bucket=``: mount your own bucket through Mountpoint for S3. Put
  ``{runtimeSessionId}`` in the prefix (the default) to give each session its
  own folder (V2 only).
* ``volume_mounts=``: EFS or S3 Files access points.
* ``architecture="X86_64"``: x86_64 microVMs on V2 (immutable after create).
* ``minimum_memory_mib=``: a committed V2 memory baseline. The unit rate is
  lower and usage can burst to 4 times the baseline.
* ``capacity_provider_arn=``: run on Instances, which are EC2 hosts in your
  account. Sessions can last up to 14 days, and you get GPUs, nested KVM and
  optionally ``privileged=True``. Instances don't support V2, session
  endpoints, session storage or S3 bucket mounts; use
  ``capacity_provider_volumes={name: path}`` for storage that persists.

Build the container from ``raitbox/agent_server/Dockerfile.runtime``
(snapshot-safe OpenSSL; see ``write_build_context``) and push it to ECR first.
"""

from __future__ import annotations

import argparse
import shutil
import time
from pathlib import Path
from typing import Any

import boto3

from ..core.errors import InvalidArgumentException

_AGENT_SERVER_DIR = Path(__file__).resolve().parent.parent / "agent_server"
_PORT_MIN, _PORT_MAX, _RESERVED_PORTS = 8000, 12000, {8443}
_MAX_PORT_ENTRIES = 5
_MICROVM_MAX_LIFETIME = 8 * 3600  # 8 h per compute lifecycle on microVMs
_INSTANCES_MAX_LIFETIME = 14 * 24 * 3600  # 14 days on Instances
_FAILED = {"CREATE_FAILED", "UPDATE_FAILED", "DELETE_FAILED"}
DEFAULT_SESSION_STORAGE = "/mnt/workspace"
DEFAULT_S3_PREFIX = "raitbox/{runtimeSessionId}/"


def allowed_ports_config(ports: list[int | tuple[int, int]]) -> list[dict[str, Any]]:
    """Validate ports or ``(from, to)`` ranges into the ``allowedPorts`` shape."""
    if not 1 <= len(ports) <= _MAX_PORT_ENTRIES:
        raise InvalidArgumentException(f"allowed_ports takes 1-{_MAX_PORT_ENTRIES} entries")
    spans: list[tuple[int, int]] = []
    out: list[dict[str, Any]] = []
    for entry in ports:
        lo, hi = entry if isinstance(entry, tuple) else (entry, entry)
        if not (_PORT_MIN <= lo <= hi <= _PORT_MAX):
            raise InvalidArgumentException(
                f"allowed port {entry!r} must be within {_PORT_MIN}-{_PORT_MAX} (from <= to)"
            )
        if any(lo <= r <= hi for r in _RESERVED_PORTS):
            raise InvalidArgumentException(f"allowed port {entry!r} includes reserved port 8443")
        if any(lo <= s_hi and s_lo <= hi for s_lo, s_hi in spans):
            raise InvalidArgumentException(f"allowed port {entry!r} overlaps another entry")
        spans.append((lo, hi))
        out.append({"port": lo} if lo == hi else {"portRange": {"from": lo, "to": hi}})
    return out


def _mount_path(path: str) -> str:
    if not 6 <= len(path) <= 200:
        raise InvalidArgumentException(f"mount path must be 6-200 characters: {path!r}")
    return path


def runtime_params(
    *,
    name: str,
    container_uri: str,
    role_arn: str,
    platform_version: str | None = None,
    architecture: str = "ARM64",
    network_mode: str = "PUBLIC",
    subnets: list[str] | None = None,
    security_groups: list[str] | None = None,
    session_storage_path: str | None = DEFAULT_SESSION_STORAGE,
    s3_bucket: str | None = None,
    s3_prefix: str = DEFAULT_S3_PREFIX,
    s3_mount_path: str = "/mnt/s3",
    volume_mounts: list[Any] | None = None,
    allowed_ports: list[int | tuple[int, int]] | None = None,
    warmup_path: str | None = None,
    minimum_memory_mib: int | None = None,
    idle_timeout: int | None = None,
    max_lifetime: int | None = None,
    capacity_provider_arn: str | None = None,
    privileged: bool = False,
    capacity_provider_volumes: dict[str, str] | None = None,
    environment_variables: dict[str, str] | None = None,
    description: str | None = None,
    tags: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build and validate the ``CreateAgentRuntime`` request (no AWS calls)."""
    instances = capacity_provider_arn is not None
    version = platform_version or (None if instances else "V2")
    v2 = version == "V2"

    if instances:
        if v2:
            raise InvalidArgumentException(
                "Instances (capacity_provider_arn) are not available on platform V2"
            )
        for flag, label in (
            (allowed_ports, "allowed_ports (session endpoints)"),
            (s3_bucket, "s3_bucket"),
            (minimum_memory_mib, "minimum_memory_mib"),
        ):
            if flag:
                raise InvalidArgumentException(f"{label} is not supported on Instances")
        session_storage_path = None  # microVM-only; Instances use capacity_provider_volumes
    else:
        if privileged or capacity_provider_volumes:
            raise InvalidArgumentException(
                "privileged / capacity_provider_volumes need capacity_provider_arn (Instances)"
            )
        if not v2 and (s3_bucket or minimum_memory_mib):
            raise InvalidArgumentException(
                "s3_bucket and minimum_memory_mib need platform_version='V2'"
            )
    if architecture not in {"ARM64", "X86_64"}:
        raise InvalidArgumentException("architecture must be 'ARM64' or 'X86_64'")
    limit = _INSTANCES_MAX_LIFETIME if instances else _MICROVM_MAX_LIFETIME
    for value, label in ((idle_timeout, "idle_timeout"), (max_lifetime, "max_lifetime")):
        if value is not None and not 60 <= value <= limit:
            raise InvalidArgumentException(f"{label} must be 60-{limit} seconds")

    network: dict[str, Any] = {"networkMode": network_mode}
    if network_mode == "VPC":
        if not subnets or not security_groups:
            raise InvalidArgumentException("network_mode='VPC' needs subnets= and security_groups=")
        network["networkModeConfig"] = {"subnets": subnets, "securityGroups": security_groups}
    elif network_mode != "PUBLIC":
        raise InvalidArgumentException("network_mode must be 'PUBLIC' or 'VPC'")

    params: dict[str, Any] = {
        "agentRuntimeName": name,
        "agentRuntimeArtifact": {"containerConfiguration": {"containerUri": container_uri}},
        "roleArn": role_arn,
        "networkConfiguration": network,
        "protocolConfiguration": {"serverProtocol": "HTTP"},
        "cpuConfigurations": [{"architecture": architecture}],
    }
    if version:
        params["platformVersion"] = version

    fs: list[dict[str, Any]] = []
    if session_storage_path:
        fs.append({"sessionStorage": {"mountPath": _mount_path(session_storage_path)}})
    if s3_bucket:
        fs.append(
            {
                "s3BucketMount": {
                    "bucket": s3_bucket,
                    "prefix": s3_prefix,
                    "mountPath": _mount_path(s3_mount_path),
                }
            }
        )
    for m in volume_mounts or []:
        member = {"efs": "efsAccessPoint", "s3files": "s3FilesAccessPoint"}.get(m.kind)
        if member is None or not m.access_point:
            raise InvalidArgumentException(
                "runtime volume_mounts need kind='efs'|'s3files' and access_point=<ARN>"
            )
        fs.append(
            {member: {"accessPointArn": m.access_point, "mountPath": _mount_path(m.mount_path)}}
        )
    for volume, path in (capacity_provider_volumes or {}).items():
        fs.append(
            {"capacityProviderVolume": {"volumeName": volume, "mountPath": _mount_path(path)}}
        )
    if len(fs) > 5:
        raise InvalidArgumentException("a runtime takes at most 5 filesystem configurations")
    if fs:
        params["filesystemConfigurations"] = fs

    if allowed_ports:
        params["allowedPorts"] = allowed_ports_config(allowed_ports)
    if warmup_path:
        params["hooksConfiguration"] = {
            "build": {"warmup": {"action": {"httpPost": {"path": warmup_path}}}}
        }
    if minimum_memory_mib:
        params["resourceConfigurations"] = [{"minimumMemoryInMiB": minimum_memory_mib}]
    lifecycle: dict[str, int] = {}
    if idle_timeout is not None:
        lifecycle["idleRuntimeSessionTimeout"] = idle_timeout
    if max_lifetime is not None:
        lifecycle["maxLifetime"] = max_lifetime
    if lifecycle:
        params["lifecycleConfiguration"] = lifecycle
    if instances:
        params["capacityProviderConfiguration"] = {
            "capacityProviderArn": capacity_provider_arn,
            "operatingSystemConfiguration": {
                "linux": {"privilegeMode": "PRIVILEGED" if privileged else "STANDARD"}
            },
        }
    if environment_variables:
        params["environmentVariables"] = environment_variables
    if description:
        params["description"] = description
    if tags:
        params["tags"] = tags
    return params


def deploy_runtime(
    *,
    region: str | None = None,
    profile: str | None = None,
    client: Any = None,
    wait: bool = True,
    poll_interval: float = 10,
    poll_deadline: float = 900,
    **options: Any,
) -> str:
    """Create the runtime and return its ARN (``template=``). See :func:`runtime_params`."""
    params = runtime_params(**options)
    if client is None:
        client = boto3.Session(profile_name=profile, region_name=region).client(
            "bedrock-agentcore-control"
        )
    resp = client.create_agent_runtime(**params)
    if wait:
        _wait_ready(client, resp["agentRuntimeId"], poll_interval, poll_deadline)
    return resp["agentRuntimeArn"]


def _wait_ready(client: Any, runtime_id: str, interval: float, deadline: float) -> None:
    end = time.time() + deadline
    while time.time() < end:
        info = client.get_agent_runtime(agentRuntimeId=runtime_id)
        status = info.get("status")
        if status == "READY":
            return
        if status in _FAILED:
            raise RuntimeError(
                f"AgentCore runtime {runtime_id} {status}: {info.get('failureReason', 'unknown')}"
            )
        time.sleep(interval)
    raise TimeoutError(f"AgentCore runtime {runtime_id} was not READY in time")


def write_build_context(dest: str | Path) -> Path:
    """Copy the runtime image build context (Dockerfile + server) into ``dest``."""
    out = Path(dest)
    out.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(_AGENT_SERVER_DIR / "Dockerfile.runtime", out / "Dockerfile")
    shutil.copyfile(_AGENT_SERVER_DIR / "runtime_server.py", out / "runtime_server.py")
    return out


def main() -> None:
    p = argparse.ArgumentParser(description="Deploy a RaitBox AgentCore Runtime sandbox")
    sub = p.add_subparsers(dest="cmd", required=True)
    ctx = sub.add_parser("context", help="write the Docker build context to a directory")
    ctx.add_argument("dest")
    dep = sub.add_parser("deploy", help="create the runtime and print its ARN")
    dep.add_argument("--name", required=True)
    dep.add_argument("--container-uri", required=True)
    dep.add_argument("--role-arn", required=True)
    dep.add_argument("--region")
    dep.add_argument("--profile")
    dep.add_argument("--architecture", default="ARM64", choices=["ARM64", "X86_64"])
    dep.add_argument("--allowed-port", type=int, action="append", dest="allowed_ports")
    dep.add_argument("--s3-bucket")
    dep.add_argument("--no-session-storage", action="store_true")
    dep.add_argument("--capacity-provider-arn")
    args = p.parse_args()
    if args.cmd == "context":
        print(write_build_context(args.dest))
        return
    arn = deploy_runtime(
        region=args.region,
        profile=args.profile,
        name=args.name,
        container_uri=args.container_uri,
        role_arn=args.role_arn,
        architecture=args.architecture,
        allowed_ports=args.allowed_ports,
        s3_bucket=args.s3_bucket,
        session_storage_path=None if args.no_session_storage else DEFAULT_SESSION_STORAGE,
        capacity_provider_arn=args.capacity_provider_arn,
    )
    print(arn)


if __name__ == "__main__":
    main()
