"""raitbox.tooling.network: VPC egress connectors for MicroVMs."""

from __future__ import annotations

from typing import Any

import pytest

from raitbox.tooling import network


class FakeLambdaCore:
    def __init__(self, states: list[str], reason: str = "") -> None:
        self.states = states
        self.reason = reason
        self.created: dict[str, Any] = {}
        self.deleted: list[str] = []

    def create_network_connector(self, **kw: Any) -> dict[str, Any]:
        self.created = kw
        return {"Arn": "arn:aws:lambda:us-east-1:1:network-connector:c", "State": "PENDING"}

    def get_network_connector(self, **kw: Any) -> dict[str, Any]:
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return {"State": state, "StateReason": self.reason}

    def delete_network_connector(self, **kw: Any) -> dict[str, Any]:
        self.deleted.append(kw["Identifier"])
        return {}

    def list_network_connectors(self, **kw: Any) -> dict[str, Any]:
        if "Marker" not in kw:
            return {
                "NetworkConnectors": [{"Name": "a", "Arn": "arn:a", "State": "ACTIVE"}],
                "NextMarker": "m",
            }
        return {"NetworkConnectors": [{"Name": "b", "Arn": "arn:b", "State": "PENDING"}]}


def _create(lc: FakeLambdaCore, **kw: Any) -> str:
    return network.create_network_connector(
        name="n",
        subnets=["subnet-1"],
        security_groups=["sg-1"],
        operator_role_arn="arn:role",
        client=lc,
        poll_interval=0,
        **kw,
    )


def test_create_waits_for_active_and_builds_vpc_config():
    lc = FakeLambdaCore(["PENDING", "ACTIVE"])
    assert _create(lc).endswith(":c")
    vpc = lc.created["Configuration"]["VpcEgressConfiguration"]
    assert vpc["SubnetIds"] == ["subnet-1"] and vpc["SecurityGroupIds"] == ["sg-1"]
    assert vpc["AssociatedComputeResourceTypes"] == ["MicroVm"]
    assert vpc["NetworkProtocol"] == "IPv4"
    assert vpc["ElasticIpConfiguration"] == {"Type": "None"}
    assert lc.created["OperatorRole"] == "arn:role" and lc.created["ClientToken"]
    assert lc.deleted == []


def test_create_failed_connector_is_deleted_and_raises():
    lc = FakeLambdaCore(["PENDING", "FAILED"], reason="InsufficientRolePermissions")
    with pytest.raises(RuntimeError, match="InsufficientRolePermissions"):
        _create(lc)
    assert lc.deleted == ["arn:aws:lambda:us-east-1:1:network-connector:c"]


def test_create_options_and_no_wait():
    lc = FakeLambdaCore(["PENDING"])
    _create(lc, elastic_ip=True, dual_stack=True, tags={"k": "v"}, wait=False)
    vpc = lc.created["Configuration"]["VpcEgressConfiguration"]
    assert vpc["ElasticIpConfiguration"] == {"Type": "ServiceManaged"}
    assert vpc["NetworkProtocol"] == "DualStack"
    assert lc.created["Tags"] == {"k": "v"}


def test_create_needs_subnets_and_groups():
    with pytest.raises(ValueError):
        network.create_network_connector(
            name="n",
            subnets=[],
            security_groups=["sg"],
            operator_role_arn="r",
            client=FakeLambdaCore(["ACTIVE"]),
        )


def test_list_paginates_and_delete():
    lc = FakeLambdaCore(["ACTIVE"])
    assert [c["name"] for c in network.list_network_connectors(client=lc)] == ["a", "b"]
    network.delete_network_connector("arn:a", client=lc)
    assert lc.deleted == ["arn:a"]
