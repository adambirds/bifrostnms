from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException, Request
from tortoise import Tortoise

from bifrostnms.api.monitor_bulk import create_bulk_monitors
from bifrostnms.database import TORTOISE_ORM
from bifrostnms.models import (
    Agent,
    AgentConfigurationState,
    AgentGroup,
    Monitor,
    MonitorAgentGroupAssignment,
    ProbeType,
    Realm,
    Target,
    TargetGroup,
    TargetGroupMembership,
)
from bifrostnms.monitoring.bulk import create_monitors_bulk
from bifrostnms.monitoring.domain import MonitoringDomainError, archive_target
from bifrostnms.schemas.monitoring_api import BulkMonitorCreate


@pytest_asyncio.fixture
async def realm() -> AsyncIterator[Realm]:
    await Tortoise.init(config=TORTOISE_ORM)
    suffix = uuid4().hex
    realm = await Realm.create(name="Bulk", slug=f"bulk-monitor-{suffix}")
    try:
        yield realm
    finally:
        await AgentConfigurationState.filter(realm=realm).delete()
        await MonitorAgentGroupAssignment.filter(realm=realm).delete()
        await TargetGroupMembership.filter(realm=realm).delete()
        await Monitor.filter(realm=realm).delete()
        await AgentGroup.filter(realm=realm).delete()
        await Agent.filter(realm=realm).delete()
        await TargetGroup.filter(realm=realm).delete()
        await Target.filter(realm=realm).delete()
        await realm.delete()
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_bulk_create_applies_monitor_to_target_group(realm: Realm) -> None:
    first = await Target.create(realm=realm, name="First", address="first.example.com")
    second = await Target.create(realm=realm, name="Second", address="second.example.com")
    group = await TargetGroup.create(realm=realm, name="Websites")
    await TargetGroupMembership.create(realm=realm, target_group=group, target=first)
    await TargetGroupMembership.create(realm=realm, target_group=group, target=second)
    agent = await Agent.create(realm=realm, name="Manchester")
    agent_group = await AgentGroup.create(realm=realm, name="UK Agents")

    created, skipped = await create_monitors_bulk(
        realm=realm,
        payload=BulkMonitorCreate(
            target_group_id=group.id,
            name_template="{target} - {probe}",
            probe_type=ProbeType.ICMP,
            interval_seconds=30,
            timeout_seconds=5,
            configuration={},
            agent_group_ids=[agent_group.id],
        ),
    )

    assert skipped == []
    assert [monitor.name for monitor in created] == ["First - ICMP", "Second - ICMP"]
    assert {monitor.target_id for monitor in created} == {first.id, second.id}
    assert (
        await MonitorAgentGroupAssignment.filter(
            realm=realm,
            agent_group=agent_group,
        ).count()
        == 2
    )
    assert await AgentConfigurationState.filter(realm=realm, agent=agent).count() == 0


@pytest.mark.asyncio
async def test_bulk_create_matches_normalized_probe_configuration(realm: Realm) -> None:
    target = await Target.create(realm=realm, name="Router", address="router.example.com")
    payload = BulkMonitorCreate(
        target_ids=[target.id],
        name_template="{target} - {probe}",
        probe_type=ProbeType.ICMP,
        interval_seconds=30,
        timeout_seconds=5,
        configuration={},
    )

    created, skipped = await create_monitors_bulk(realm=realm, payload=payload)
    assert skipped == []
    assert len(created) == 1
    assert created[0].configuration["packet_count"] == 20

    repeated, repeated_skipped = await create_monitors_bulk(
        realm=realm,
        payload=payload.model_copy(update={"name_template": "{target} alternate"}),
    )
    assert repeated == []
    assert len(repeated_skipped) == 1
    assert "equivalent monitor" in repeated_skipped[0].reason


@pytest.mark.asyncio
async def test_bulk_create_can_duplicate_and_skip_equivalent_monitor(realm: Realm) -> None:
    source_target = await Target.create(
        realm=realm,
        name="Source",
        address="source.example.com",
    )
    destination = await Target.create(
        realm=realm,
        name="Destination",
        address="destination.example.com",
    )
    source = await Monitor.create(
        realm=realm,
        target=source_target,
        name="Baseline ping",
        probe_type=ProbeType.ICMP,
        interval_seconds=30,
        timeout_seconds=5,
        configuration={
            "schema_version": 1,
            "packet_count": 20,
            "packet_interval_ms": 50,
            "per_packet_timeout_ms": 4050,
            "payload_size_bytes": 56,
            "address_family": "auto",
            "maximum_packet_loss_percent": None,
            "maximum_average_rtt_ms": None,
        },
    )

    payload = BulkMonitorCreate(
        target_ids=[destination.id],
        source_monitor_id=source.id,
        name_template="{target} - {source}",
    )
    created, skipped = await create_monitors_bulk(realm=realm, payload=payload)
    assert skipped == []
    assert len(created) == 1
    assert created[0].name == "Destination - Baseline ping"
    assert created[0].configuration == source.configuration

    repeated, repeated_skipped = await create_monitors_bulk(realm=realm, payload=payload)
    assert repeated == []
    assert len(repeated_skipped) == 1
    assert "equivalent monitor" in repeated_skipped[0].reason


def icmp_payload(**overrides: object) -> BulkMonitorCreate:
    return BulkMonitorCreate.model_validate(
        {
            "probe_type": "icmp",
            "interval_seconds": 30,
            "timeout_seconds": 5,
            "configuration": {},
            **overrides,
        }
    )


@pytest.mark.asyncio
async def test_bulk_create_is_atomic_when_a_later_target_is_rejected(realm: Realm) -> None:
    short = await Target.create(realm=realm, name="A", address="a.example.com")
    long = await Target.create(realm=realm, name="B" * 200, address="b.example.com")
    agent = await Agent.create(realm=realm, name="Manchester")

    with pytest.raises(MonitoringDomainError, match="longer than 200"):
        await create_monitors_bulk(
            realm=realm,
            payload=icmp_payload(target_ids=[short.id, long.id], agent_ids=[agent.id]),
        )

    assert await Monitor.filter(realm=realm).count() == 0
    assert await AgentConfigurationState.filter(realm=realm).count() == 0


@pytest.mark.asyncio
async def test_bulk_create_ignores_archived_group_members(realm: Realm) -> None:
    active = await Target.create(realm=realm, name="Active", address="active.example.com")
    archived = await Target.create(realm=realm, name="Archived", address="old.example.com")
    group = await TargetGroup.create(realm=realm, name="Mixed")
    for target in (active, archived):
        await TargetGroupMembership.create(realm=realm, target_group=group, target=target)
    await archive_target(realm=realm, target=archived)

    created, skipped = await create_monitors_bulk(
        realm=realm, payload=icmp_payload(target_group_id=group.id)
    )

    assert [monitor.target_id for monitor in created] == [active.id]
    assert skipped == []
    with pytest.raises(MonitoringDomainError, match="do not exist"):
        await create_monitors_bulk(realm=realm, payload=icmp_payload(target_ids=[archived.id]))


@pytest.mark.asyncio
async def test_bulk_create_keeps_braces_in_target_names_literal(realm: Realm) -> None:
    target = await Target.create(realm=realm, name="Edge {address}", address="edge.example.com")

    created, _ = await create_monitors_bulk(
        realm=realm, payload=icmp_payload(target_ids=[target.id])
    )
    assert created[0].name == "Edge {address} - ICMP"

    for template in ("{target} {unknown}", "{target", "target}"):
        with pytest.raises(MonitoringDomainError, match="only support"):
            await create_monitors_bulk(
                realm=realm,
                payload=icmp_payload(
                    target_ids=[target.id], name_template=template, skip_existing=False
                ),
            )


@pytest.mark.asyncio
async def test_bulk_create_reports_duplicate_and_archived_names(realm: Realm) -> None:
    first = await Target.create(realm=realm, name="First", address="first.example.com")
    second = await Target.create(realm=realm, name="Second", address="second.example.com")
    payload = icmp_payload(target_ids=[first.id, second.id], name_template="Shared")

    created, skipped = await create_monitors_bulk(realm=realm, payload=payload)
    assert len(created) == 1
    assert [item.reason for item in skipped] == ["A monitor named 'Shared' already exists"]

    await archive_target(realm=realm, target=first)
    created, skipped = await create_monitors_bulk(
        realm=realm, payload=icmp_payload(target_ids=[second.id], name_template="Shared")
    )
    assert created == []
    assert [item.reason for item in skipped] == ["A monitor named 'Shared' already exists"]


@pytest.mark.asyncio
async def test_bulk_create_survives_a_concurrent_name_conflict(realm: Realm) -> None:
    first = await Target.create(realm=realm, name="First", address="first.example.com")
    second = await Target.create(realm=realm, name="Second", address="second.example.com")

    async def conflicting_create(**kwargs: Any) -> Monitor:
        if kwargs["target"] == first:
            # Violate the realm-unique name the way a racing request would.
            await Monitor.create(**kwargs)
        return await Monitor.create(**kwargs)

    with patch("bifrostnms.monitoring.bulk.create_monitor", conflicting_create):
        created, skipped = await create_monitors_bulk(
            realm=realm, payload=icmp_payload(target_ids=[first.id, second.id])
        )

    assert [monitor.name for monitor in created] == ["Second - ICMP"]
    assert [item.target_id for item in skipped] == [first.id]
    assert await Monitor.filter(realm=realm).count() == 1


@pytest.mark.asyncio
async def test_bulk_endpoint_rejects_icmp_sequence_exceeding_timeout(realm: Realm) -> None:
    target = await Target.create(realm=realm, name="Router", address="router.example.com")
    with (
        patch(
            "bifrostnms.api.monitor_bulk.require_realm_permission",
            AsyncMock(return_value=SimpleNamespace(realm=realm)),
        ),
        pytest.raises(HTTPException) as error,
    ):
        await create_bulk_monitors(
            icmp_payload(
                target_ids=[target.id],
                timeout_seconds=1,
                configuration={"packet_count": 100, "packet_interval_ms": 1000},
            ),
            cast(Request, SimpleNamespace()),
        )
    assert error.value.status_code == 422
    assert "does not fit" in error.value.detail
