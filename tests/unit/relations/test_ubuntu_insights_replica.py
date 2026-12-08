# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Tests for migration coordination through the replica relation."""

import dataclasses

import ops
import pytest
from ops import testing

from charm import CONTAINER_NAME, ServiceType
from relations.ubuntu_insights_replica import UbuntuInsightsReplica
from tests.unit.conftest import MIGRATE_COMMAND


def _replica(state):
    return state.get_relations(UbuntuInsightsReplica.RELATION_NAME)[0]


def _with_migrated_version(state, version="1.0.0", **changes):
    replica = dataclasses.replace(
        _replica(state),
        local_app_data={UbuntuInsightsReplica.MIGRATED_VERSION_KEY: version},
        **changes,
    )
    return dataclasses.replace(
        state,
        relations={
            replica if relation.id == replica.id else relation for relation in state.relations
        },
    )


def _migrate_calls(ctx):
    return [args for args in ctx.exec_history[CONTAINER_NAME] if args.command == MIGRATE_COMMAND]


def test_non_leader_starts_ingest_without_running_migrations(ctx, ready_state):
    state_in = dataclasses.replace(_with_migrated_version(ready_state), leader=False)

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.ActiveStatus()
    assert container.service_statuses[ServiceType.INGEST.value] == ops.pebble.ServiceStatus.ACTIVE
    assert not _migrate_calls(ctx)


def test_non_leader_waits_for_migrations(ctx, ready_state):
    state_out = ctx.run(ctx.on.config_changed(), dataclasses.replace(ready_state, leader=False))

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.WaitingStatus("Waiting for leader to run migrations")
    assert ServiceType.INGEST.value not in container.plan.services
    assert container.service_statuses == {ServiceType.WEB.value: ops.pebble.ServiceStatus.ACTIVE}
    assert not _migrate_calls(ctx)


@pytest.mark.parametrize("recorded_version", ["0.9.0", "1.1.0"])
def test_non_leader_waits_for_its_own_workload_version(ctx, ready_state, recorded_version):
    state_in = dataclasses.replace(
        _with_migrated_version(ready_state, recorded_version), leader=False
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.unit_status == testing.WaitingStatus("Waiting for leader to run migrations")
    assert ServiceType.INGEST.value not in state_out.get_container(CONTAINER_NAME).plan.services


def test_replica_relation_change_starts_ingest(ctx, ready_state):
    waiting = ctx.run(ctx.on.config_changed(), dataclasses.replace(ready_state, leader=False))
    state_in = _with_migrated_version(waiting, peers_data={1: {}})

    state_out = ctx.run(ctx.on.relation_changed(_replica(state_in), remote_unit=1), state_in)

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.ActiveStatus()
    assert container.service_statuses[ServiceType.INGEST.value] == ops.pebble.ServiceStatus.ACTIVE
    assert not _migrate_calls(ctx)


def test_leader_reconciles_on_its_own_replica_relation_change(ctx, ready_state):
    """Juju also notifies the leader of changes to replica application data."""
    state_in = _with_migrated_version(ready_state, peers_data={1: {}})

    state_out = ctx.run(ctx.on.relation_changed(_replica(state_in), remote_unit=1), state_in)

    assert state_out.unit_status == testing.ActiveStatus()
    assert _replica(state_out).local_app_data == {
        UbuntuInsightsReplica.MIGRATED_VERSION_KEY: "1.0.0"
    }
    assert len(_migrate_calls(ctx)) == 1


@pytest.mark.parametrize("leader", [True, False])
def test_missing_replica_relation_waits(ctx, ready_state, leader):
    replica = _replica(ready_state)
    state_in = dataclasses.replace(
        ready_state,
        leader=leader,
        relations={relation for relation in ready_state.relations if relation.id != replica.id},
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.unit_status == testing.WaitingStatus("Waiting for replica relation")
    assert ServiceType.INGEST.value not in state_out.get_container(CONTAINER_NAME).plan.services
    assert len(_migrate_calls(ctx)) == int(leader)
