"""Create custom AgentCore Code Interpreters for the ``agentcore-ci`` backend.

The default interpreter (``aws.codeinterpreter.v1``) has fixed settings. A custom
interpreter adds a network mode, an execution role, file system mounts and CA
certificates that apply to every session. Pass the returned identifier as
``template=`` to ``Sandbox.create(backend="agentcore-ci", ...)``.

Network modes:

* ``SANDBOX`` (default here): no network access. The safest choice for running
  untrusted, model-written code.
* ``PUBLIC``: outbound internet access.
* ``VPC``: outbound access only through your subnets and security groups
  (``subnets=``, ``security_groups=``).

Usage::

    from raitbox.tooling.code_interpreter import create_code_interpreter
    ci_id = create_code_interpreter(name="raitbox_ci", network_mode="SANDBOX")
    sbx = Sandbox.create(template=ci_id, backend="agentcore-ci")
"""

from __future__ import annotations

import contextlib
import time
from typing import Any

import boto3

from ..backends.agentcore_ci import certificate_locations, filesystem_configurations
from ..core.errors import InvalidArgumentException

_NETWORK_MODES = {"SANDBOX", "PUBLIC", "VPC"}
_FAILED = {"CREATE_FAILED", "DELETE_FAILED"}


def create_code_interpreter(
    *,
    name: str,
    network_mode: str = "SANDBOX",
    subnets: list[str] | None = None,
    security_groups: list[str] | None = None,
    execution_role_arn: str | None = None,
    volume_mounts: list[Any] | None = None,
    certificates: list[str] | None = None,
    description: str | None = None,
    tags: dict[str, str] | None = None,
    region: str | None = None,
    profile: str | None = None,
    client: Any = None,
    wait: bool = True,
    poll_interval: float = 5,
    poll_deadline: float = 600,
) -> str:
    """Create a custom Code Interpreter and return its id (``template=``).

    ``volume_mounts`` takes ``VolumeMount(fs_arn, path, kind="efs"|"s3files",
    access_point=ap_arn)``; ``certificates`` takes Secrets Manager secret ARNs.
    """
    mode = network_mode.upper()
    if mode not in _NETWORK_MODES:
        raise InvalidArgumentException(f"network_mode must be one of {sorted(_NETWORK_MODES)}")
    network: dict[str, Any] = {"networkMode": mode}
    if mode == "VPC":
        if not subnets or not security_groups:
            raise InvalidArgumentException("network_mode='VPC' needs subnets= and security_groups=")
        network["vpcConfig"] = {"subnets": subnets, "securityGroups": security_groups}
    elif subnets or security_groups:
        raise InvalidArgumentException("subnets/security_groups apply only to network_mode='VPC'")

    params: dict[str, Any] = {"name": name, "networkConfiguration": network}
    if execution_role_arn:
        params["executionRoleArn"] = execution_role_arn
    if volume_mounts:
        if mode != "VPC":
            raise InvalidArgumentException(
                "volume_mounts need network_mode='VPC' (the service rejects them otherwise)"
            )
        params["filesystemConfigurations"] = filesystem_configurations(volume_mounts)
    if certificates:
        params["certificates"] = certificate_locations(certificates)
    if description:
        params["description"] = description
    if tags:
        params["tags"] = tags

    if client is None:
        client = boto3.Session(profile_name=profile, region_name=region).client(
            "bedrock-agentcore-control"
        )
    resp = client.create_code_interpreter(**params)
    ci_id = resp["codeInterpreterId"]
    if wait:
        try:
            _wait_ready(client, ci_id, poll_interval, poll_deadline)
        except (RuntimeError, TimeoutError):
            # Don't leave a failed (or stuck) interpreter behind in the account.
            with contextlib.suppress(Exception):
                client.delete_code_interpreter(codeInterpreterId=ci_id)
            raise
    return ci_id


def _wait_ready(client: Any, ci_id: str, interval: float, deadline: float) -> None:
    end = time.time() + deadline
    while time.time() < end:
        info = client.get_code_interpreter(codeInterpreterId=ci_id)
        status = info.get("status")
        if status == "READY":
            return
        if status in _FAILED:
            raise RuntimeError(
                f"Code Interpreter {ci_id} {status}: {info.get('failureReason', 'unknown')}"
            )
        time.sleep(interval)
    raise TimeoutError(f"Code Interpreter {ci_id} was not READY in time")


def delete_code_interpreter(
    ci_id: str, *, region: str | None = None, profile: str | None = None, client: Any = None
) -> None:
    """Delete a custom Code Interpreter by id."""
    if client is None:
        client = boto3.Session(profile_name=profile, region_name=region).client(
            "bedrock-agentcore-control"
        )
    client.delete_code_interpreter(codeInterpreterId=ci_id)
