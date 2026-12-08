"""Create and delete Lambda network connectors (a MicroVM's path into your VPC).

A MicroVM has no route into your VPC by default. A **VPC egress network
connector** (Lambda Core API) puts ENIs in your subnets, and a MicroVM started
with ``Sandbox.create(backend="microvm", egress_connectors=[arn])`` sends its
outbound traffic through them. That's how it reaches private resources such as
an EFS mount target, a database or an internal API.

    from raitbox.tooling.network import create_network_connector

    arn = create_network_connector(
        name="raitbox-vpc",
        subnets=["subnet-..."],
        security_groups=["sg-..."],
        operator_role_arn="arn:aws:iam::ACCT:role/lambda-network-operator",
    )

The operator role is assumed by Lambda to manage the ENIs. It needs
``ec2:CreateNetworkInterface``, ``ec2:DeleteNetworkInterface`` and the related
``ec2:Describe*`` calls (plus ``ec2:AllocateAddress``/``AssociateAddress`` with
``elastic_ip=True``). The connector stays in your account until you call
:func:`delete_network_connector`.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from typing import Any

import boto3

_FAILED = {"FAILED", "DELETE_FAILED", "INACTIVE"}


def _client(client: Any, region: str | None, profile: str | None) -> Any:
    if client is not None:
        return client
    return boto3.Session(profile_name=profile, region_name=region).client("lambda-core")


def create_network_connector(
    *,
    name: str,
    subnets: list[str],
    security_groups: list[str],
    operator_role_arn: str,
    elastic_ip: bool = False,
    dual_stack: bool = False,
    tags: dict[str, str] | None = None,
    wait: bool = True,
    timeout: float = 900,
    poll_interval: float = 10,
    region: str | None = None,
    profile: str | None = None,
    client: Any = None,
) -> str:
    """Create a VPC egress connector for MicroVMs and return its ARN.

    With ``wait=True`` (the default) this blocks until the connector is
    ``ACTIVE`` (provisioning can take up to 10 minutes). A connector that ends
    in a failed state is deleted and the reason is raised as ``RuntimeError``.
    """
    if not subnets or not security_groups:
        raise ValueError("create_network_connector needs subnets and security_groups")
    lc = _client(client, region, profile)
    vpc: dict[str, Any] = {
        "SubnetIds": list(subnets),
        "SecurityGroupIds": list(security_groups),
        "NetworkProtocol": "DualStack" if dual_stack else "IPv4",
        "AssociatedComputeResourceTypes": ["MicroVm"],
        "ElasticIpConfiguration": {"Type": "ServiceManaged" if elastic_ip else "None"},
    }
    params: dict[str, Any] = {
        "Name": name,
        "Configuration": {"VpcEgressConfiguration": vpc},
        "OperatorRole": operator_role_arn,
        "ClientToken": str(uuid.uuid4()),
    }
    if tags:
        params["Tags"] = tags
    resp = lc.create_network_connector(**params)
    arn = resp["Arn"]
    if wait:
        try:
            _wait_active(lc, arn, timeout, poll_interval)
        except (RuntimeError, TimeoutError):
            with contextlib.suppress(Exception):
                lc.delete_network_connector(Identifier=arn)
            raise
    return arn


def _wait_active(lc: Any, arn: str, timeout: float, interval: float) -> None:
    end = time.time() + timeout
    while True:
        got = lc.get_network_connector(Identifier=arn)
        state = got.get("State")
        if state == "ACTIVE":
            return
        if state in _FAILED:
            reason = got.get("StateReason") or got.get("StateReasonCode") or "no reason given"
            raise RuntimeError(f"network connector {arn} is {state}: {reason}")
        if time.time() > end:
            raise TimeoutError(f"network connector {arn} still {state} after {timeout:.0f}s")
        time.sleep(interval)


def delete_network_connector(
    identifier: str,
    *,
    region: str | None = None,
    profile: str | None = None,
    client: Any = None,
) -> None:
    """Delete a network connector (ID, name or ARN). MicroVMs using it lose VPC egress."""
    _client(client, region, profile).delete_network_connector(Identifier=identifier)


def list_network_connectors(
    *,
    region: str | None = None,
    profile: str | None = None,
    client: Any = None,
) -> list[dict[str, Any]]:
    """List the account's network connectors (name, ARN, state)."""
    lc = _client(client, region, profile)
    out: list[dict[str, Any]] = []
    marker: str | None = None
    while True:
        resp = lc.list_network_connectors(**({"Marker": marker} if marker else {}))
        for c in resp.get("NetworkConnectors", []):
            out.append({"name": c.get("Name"), "arn": c.get("Arn"), "state": c.get("State")})
        marker = resp.get("NextMarker")
        if not marker:
            return out
