from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from tortoise import Tortoise, connections

from bifrostnms.config import get_settings
from bifrostnms.database import TORTOISE_ORM
from bifrostnms.models import Agent, Monitor, ProbeType, Realm, Target
from bifrostnms.monitoring.target_dashboard import _target_headline, query_target_summaries
from bifrostnms.schemas.dashboard import IcmpProbeResult, MonitorHeadline, TargetMonitorSummary


def monitor(headline: MonitorHeadline, *, enabled: bool = True) -> TargetMonitorSummary:
    return TargetMonitorSummary(
        monitor_id=uuid4(),
        monitor_name="Probe",
        probe_type=ProbeType.ICMP,
        headline=headline,
        enabled=enabled,
        effective_agents=1,
        healthy_agents=1 if headline == "healthy" else 0,
        unhealthy_agents=1 if headline == "unhealthy" else 0,
        unavailable_agents=0,
        coverage_percent=100,
    )


def test_target_headline_requires_all_monitors_to_be_healthy() -> None:
    assert _target_headline([monitor("healthy"), monitor("healthy")], enabled=True) == "healthy"
    assert _target_headline([monitor("healthy"), monitor("degraded")], enabled=True) == "degraded"
    assert _target_headline([monitor("healthy"), monitor("unhealthy")], enabled=True) == "unhealthy"
    assert _target_headline([monitor("healthy"), monitor("unknown")], enabled=True) == "unknown"


def test_target_headline_handles_disabled_and_unmonitored_targets() -> None:
    assert _target_headline([], enabled=True) == "unknown"
    assert _target_headline([monitor("healthy")], enabled=False) == "disabled"


def test_target_headline_ignores_disabled_monitors() -> None:
    paused = monitor("disabled", enabled=False)
    assert _target_headline([monitor("healthy"), paused], enabled=True) == "healthy"
    assert _target_headline([paused], enabled=True) == "disabled"
    # An enabled monitor without agents also reports "disabled" but has no trusted state.
    assert _target_headline([monitor("healthy"), monitor("disabled")], enabled=True) == "unknown"


@pytest_asyncio.fixture
async def realm() -> AsyncIterator[Realm]:
    await Tortoise.init(config=TORTOISE_ORM)
    item = await Realm.create(name="Dashboard", slug=f"target-dashboard-{uuid4().hex}")
    try:
        yield item
    finally:
        connection = connections.get("default")
        await connection.execute_query("DELETE FROM icmp_results WHERE realm_id = $1", [item.id])
        await connection.execute_query("DELETE FROM observations WHERE realm_id = $1", [item.id])
        await Monitor.filter(realm=item).delete()
        await Agent.filter(realm=item).delete()
        await Target.filter(realm=item).delete()
        await item.delete()
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_target_summary_uses_latest_result_of_current_probe_type(realm: Realm) -> None:
    target = await Target.create(realm=realm, name="Router", address="router.example.com")
    agent = await Agent.create(realm=realm, name="Manchester")
    probe = await Monitor.create(
        realm=realm,
        target=target,
        name="Ping",
        probe_type=ProbeType.ICMP,
        interval_seconds=30,
        timeout_seconds=5,
    )
    connection = connections.get("default")
    now = datetime.now(UTC)
    for minutes, rtt in ((10, 99.0), (5, 12.5)):
        scheduled_at = now - timedelta(minutes=minutes)
        observation_id = uuid4()
        await connection.execute_query(
            """
            INSERT INTO observations (
                scheduled_at, observation_id, realm_id, agent_id, monitor_id,
                probe_type, monitor_revision, agent_config_revision, started_at,
                finished_at, execution_status, assessment
            ) VALUES ($1, $2, $3, $4, $5, 'icmp', 1, 1, $1, $1, 'completed', 'healthy')
            """,
            [scheduled_at, observation_id, realm.id, agent.id, probe.id],
        )
        await connection.execute_query(
            """
            INSERT INTO icmp_results (
                scheduled_at, observation_id, realm_id, agent_id, monitor_id,
                packets_sent, packets_received, packet_loss_percent, median_rtt_ms,
                rtt_samples_ms
            ) VALUES ($1, $2, $3, $4, $5, 1, 1, 0, $6::float8, ARRAY[$6::float8])
            """,
            [scheduled_at, observation_id, realm.id, agent.id, probe.id, rtt],
        )

    [summary] = await query_target_summaries(realm_id=realm.id, settings=get_settings())
    result = summary.monitors[0].latest_result
    assert isinstance(result, IcmpProbeResult)
    assert result.median_rtt_ms == 12.5
    assert summary.monitors[0].latest_agent_name == "Manchester"

    # Results of the previous probe type must not be presented as the new type's.
    await Monitor.filter(id=probe.id).update(probe_type=ProbeType.TCP)
    [summary] = await query_target_summaries(realm_id=realm.id, settings=get_settings())
    assert summary.monitors[0].latest_result is None
    assert summary.monitors[0].latest_scheduled_at is None
