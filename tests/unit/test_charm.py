# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.
#
# Learn more about testing at: https://juju.is/docs/sdk/testing


import dataclasses
import json
import logging
import uuid
from unittest.mock import patch

import ops
import psycopg
import pytest
from charms.data_platform_libs.v0.data_interfaces import (
    DatabaseCreatedEvent,
    DatabaseEndpointsChangedEvent,
)
from ops import testing

from charm import (
    CONTAINER_NAME,
    INGEST_ALLOWLIST_PATH,
    INGEST_PLACEHOLDER_COMMAND,
    INGEST_PROMETHEUS_PORT,
    WEB_ALLOWLIST_PATH,
    WEB_PORT,
    WEB_PROMETHEUS_PORT,
    ServiceType,
    UbuntuInsightsCharm,
)
from relations.ubuntu_insights_replica import UbuntuInsightsReplica
from tests.unit.conftest import MIGRATE_COMMAND, version_exec

REPLICA_ENDPOINT = UbuntuInsightsReplica.RELATION_NAME
REPORTS_CACHE_MOUNT_LOCATION = "/var/lib/ubuntu-insights/"
APP_NAME = "ubuntu-insights-server-k8s"
NGINX_ROUTE_RELATION = testing.Relation(endpoint="nginx-route", interface="nginx-route")


def test_reconcile_is_bound_to_exactly_the_routed_events(ctx, ready_state):
    observed = []
    real_observe = ops.Framework.observe

    def recording_observe(framework, bound_event, observer):
        if getattr(observer, "__func__", None) is UbuntuInsightsCharm._reconcile:
            observed.append((bound_event.event_kind, bound_event.event_type))
        real_observe(framework, bound_event, observer)

    with patch.object(ops.Framework, "observe", recording_observe):
        ctx.run(ctx.on.config_changed(), ready_state)

    assert set(observed) == {
        ("config_changed", ops.ConfigChangedEvent),
        ("upgrade_charm", ops.UpgradeCharmEvent),
        ("leader_elected", ops.LeaderElectedEvent),
        ("start", ops.StartEvent),
        ("ubuntu_insights_server_pebble_ready", ops.PebbleReadyEvent),
        ("reports_cache_storage_attached", ops.StorageAttachedEvent),
        ("database_relation_changed", ops.RelationChangedEvent),
        ("database_relation_broken", ops.RelationBrokenEvent),
        ("nginx_route_relation_changed", ops.RelationChangedEvent),
        ("secret_changed", ops.SecretChangedEvent),
        ("database_created", DatabaseCreatedEvent),
        ("endpoints_changed", DatabaseEndpointsChangedEvent),
        ("ubuntu_insights_replica_relation_created", ops.RelationCreatedEvent),
        ("ubuntu_insights_replica_relation_changed", ops.RelationChangedEvent),
    }
    assert len(observed) == 14


def test_invalid_config_blocks_and_does_not_publish_route(ctx, ready_state):
    route = NGINX_ROUTE_RELATION
    state_in = dataclasses.replace(
        ready_state,
        config={"external-hostname": "Not_A_Hostname"},
        relations=ready_state.relations | {route},
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.unit_status == testing.BlockedStatus("Invalid config: external-hostname")
    assert "Not_A_Hostname" not in state_out.unit_status.message
    assert state_out.get_relation(route.id).local_app_data == {}


DB_ENVIRONMENT = {
    "UBUNTU_INSIGHTS_INGEST_SERVICE_DBCONFIG_HOST": "example.com",
    "UBUNTU_INSIGHTS_INGEST_SERVICE_DBCONFIG_PORT": "5432",
    "UBUNTU_INSIGHTS_INGEST_SERVICE_DBCONFIG_USER": "foo",
    "UBUNTU_INSIGHTS_INGEST_SERVICE_DBCONFIG_PASSWORD": "bar",
    "UBUNTU_INSIGHTS_INGEST_SERVICE_DBCONFIG_DBNAME": "insights",
}

WEB_COMMAND = (
    f"/bin/ubuntu-insights-web-service "
    f"{WEB_ALLOWLIST_PATH} "
    f"--listen-port={WEB_PORT} "
    f"--reports-dir={REPORTS_CACHE_MOUNT_LOCATION} "
    f"--metrics-port={WEB_PROMETHEUS_PORT} "
    "--json-logs "
    "-v"
)
INGEST_COMMAND = (
    f"/bin/ubuntu-insights-ingest-service "
    f"{INGEST_ALLOWLIST_PATH} "
    f"--reports-dir={REPORTS_CACHE_MOUNT_LOCATION} "
    f"--metrics-port={INGEST_PROMETHEUS_PORT} "
    "--json-logs "
    "-v"
)


def test_ready_state_converges_workload(ctx, ready_state, mock_database):
    state_in = dataclasses.replace(
        ready_state,
        config={
            "web-apps": "linux",
            "ingest-apps": "linux",
            "web-legacy": False,
            "ingest-legacy": False,
        },
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    container = state_out.get_container(CONTAINER_NAME)
    expected_plan = {
        "services": {
            ServiceType.WEB.value: {
                "override": "replace",
                "summary": "web service",
                "command": WEB_COMMAND,
                "startup": "enabled",
            },
            ServiceType.INGEST.value: {
                "override": "replace",
                "summary": "ingest service",
                "command": INGEST_COMMAND,
                "startup": "enabled",
                "environment": DB_ENVIRONMENT,
            },
        },
        "checks": {
            "web-service-ready": {
                "override": "replace",
                "level": "ready",
                "http": {"url": "http://localhost:8080/version"},
            },
        },
    }
    assert container.plan == expected_plan
    assert container.service_statuses[ServiceType.WEB.value] == ops.pebble.ServiceStatus.ACTIVE
    assert container.service_statuses[ServiceType.INGEST.value] == ops.pebble.ServiceStatus.ACTIVE

    assert state_out.opened_ports == {testing.TCPPort(WEB_PORT)}
    assert _allowlist(ctx, state_out, WEB_ALLOWLIST_PATH) == ["linux"]
    assert _allowlist(ctx, state_out, INGEST_ALLOWLIST_PATH) == ["linux"]

    migrate_calls = [
        args for args in ctx.exec_history[CONTAINER_NAME] if args.command == MIGRATE_COMMAND
    ]
    assert len(migrate_calls) == 1
    assert migrate_calls[0].environment == DB_ENVIRONMENT
    assert migrate_calls[0].timeout == 120

    replica = state_out.get_relations(REPLICA_ENDPOINT)[0]
    assert replica.local_app_data == {}
    assert uuid.UUID(replica.local_unit_data["migrations-notice"])
    assert mock_database.connection.commit.call_count == 1
    assert state_out.workload_version == "1.0.0"
    assert state_out.unit_status == testing.ActiveStatus()


def test_ingest_is_not_replanned_before_the_migrations_ran(ctx, ready_state):
    """A replan starts the ingest service, so none may happen before the migrations ran."""
    real_replan = ops.Container.replan
    migrations_ran_before_each_replan = []

    def recording_replan(container, *args, **kwargs):
        history = ctx.exec_history[CONTAINER_NAME]
        migrations_ran_before_each_replan.append(
            any(args.command == MIGRATE_COMMAND for args in history)
        )
        return real_replan(container, *args, **kwargs)

    with patch.object(ops.Container, "replan", recording_replan):
        state_out = ctx.run(ctx.on.config_changed(), ready_state)

    assert migrations_ran_before_each_replan
    assert all(migrations_ran_before_each_replan)
    container = state_out.get_container(CONTAINER_NAME)
    assert container.service_statuses[ServiceType.INGEST.value] == ops.pebble.ServiceStatus.ACTIVE


LEGACY_ALLOWLIST_ENTRIES = (
    "ubuntu-report/ubuntu/desktop/18.04",
    "ubuntu-report/ubuntu/desktop/18.10",
    "ubuntu-report/ubuntu/desktop/20.04",
    "ubuntu-report/ubuntu/desktop/20.10",
    "ubuntu-report/ubuntu/desktop/21.04",
    "ubuntu-report/ubuntu/desktop/21.10",
    "ubuntu-report/ubuntu/desktop/22.04",
    "ubuntu-report/ubuntu/desktop/22.10",
    "ubuntu-report/ubuntu/desktop/23.04",
    "ubuntu-report/ubuntu/desktop/23.10",
    "ubuntu-report/ubuntu/desktop/24.04",
    "ubuntu-report/ubuntu/desktop/24.10",
    "ubuntu-report/ubuntu/desktop/25.04",
    "ubuntu-report/ubuntu/desktop/25.10",
    "ubuntu-report/ubuntu/desktop/26.04",
)


def _allowlist_text(ctx, state_out, path):
    container_fs = state_out.get_container(CONTAINER_NAME).get_filesystem(ctx)
    return (container_fs / path.lstrip("/")).read_text()


def _allowlist(ctx, state_out, path):
    return json.loads(_allowlist_text(ctx, state_out, path))["allowList"]


def test_allowlists_are_written_per_service(ctx, ready_state):
    state_in = dataclasses.replace(
        ready_state,
        config={
            "web-apps": "linux",
            "ingest-apps": "linux, windows",
            "web-legacy": False,
            "ingest-legacy": False,
        },
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert _allowlist(ctx, state_out, WEB_ALLOWLIST_PATH) == ["linux"]
    assert _allowlist(ctx, state_out, INGEST_ALLOWLIST_PATH) == ["linux", "windows"]


@pytest.mark.parametrize("web_legacy", [True, False])
@pytest.mark.parametrize("ingest_legacy", [True, False])
def test_legacy_entries_follow_each_toggle(ctx, ready_state, web_legacy, ingest_legacy):
    state_in = dataclasses.replace(
        ready_state,
        config={
            "web-apps": "linux",
            "ingest-apps": "linux",
            "web-legacy": web_legacy,
            "ingest-legacy": ingest_legacy,
        },
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    expected_web = ["linux", *LEGACY_ALLOWLIST_ENTRIES] if web_legacy else ["linux"]
    expected_ingest = ["linux", *LEGACY_ALLOWLIST_ENTRIES] if ingest_legacy else ["linux"]
    assert _allowlist(ctx, state_out, WEB_ALLOWLIST_PATH) == expected_web
    assert _allowlist(ctx, state_out, INGEST_ALLOWLIST_PATH) == expected_ingest


def test_duplicate_entries_are_removed_keeping_order(ctx, ready_state):
    duplicate = "ubuntu-report/ubuntu/desktop/24.04"
    state_in = dataclasses.replace(
        ready_state,
        config={
            "web-apps": f"{duplicate}, linux",
            "ingest-apps": "",
            "web-legacy": True,
            "ingest-legacy": False,
        },
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    expected = [
        duplicate,
        "linux",
        *(entry for entry in LEGACY_ALLOWLIST_ENTRIES if entry != duplicate),
    ]
    allowlist = _allowlist(ctx, state_out, WEB_ALLOWLIST_PATH)
    assert allowlist == expected
    assert allowlist.count(duplicate) == 1


def test_empty_allowlist_is_written(ctx, ready_state):
    state_in = dataclasses.replace(
        ready_state,
        config={
            "web-apps": "",
            "ingest-apps": "",
            "web-legacy": False,
            "ingest-legacy": False,
        },
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert _allowlist(ctx, state_out, WEB_ALLOWLIST_PATH) == []
    assert _allowlist(ctx, state_out, INGEST_ALLOWLIST_PATH) == []
    assert _allowlist_text(ctx, state_out, WEB_ALLOWLIST_PATH) == '{\n  "allowList": []\n}'


def test_allowlist_json_is_indented(ctx, ready_state):
    state_in = dataclasses.replace(
        ready_state,
        config={
            "web-apps": "linux",
            "ingest-apps": "linux",
            "web-legacy": False,
            "ingest-legacy": False,
        },
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert _allowlist_text(ctx, state_out, WEB_ALLOWLIST_PATH) == (
        '{\n  "allowList": [\n    "linux"\n  ]\n}'
    )


DATABASE_RELATION_NO_DATA = testing.Relation(
    endpoint="database",
    interface="postgresql_client",
    remote_app_name="postgresql-k8s",
)


def test_database_environment_is_passed_to_ingest(ctx, ready_state):
    state_out = ctx.run(ctx.on.config_changed(), ready_state)

    ingest = state_out.get_container(CONTAINER_NAME).plan.services[ServiceType.INGEST.value]
    assert ingest.environment == DB_ENVIRONMENT


def test_no_database_relation_blocks(ctx, ready_state):
    state_in = dataclasses.replace(ready_state, relations=set())

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.unit_status == testing.BlockedStatus("Missing database relation")


def test_database_without_data_waits(ctx, ready_state):
    state_in = dataclasses.replace(ready_state, relations={DATABASE_RELATION_NO_DATA})

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.unit_status == testing.WaitingStatus("Waiting for database")
    # The database relation's own events wake the unit, so the event is not deferred.
    assert state_out.deferred == []


def test_ingest_is_stopped_without_database_relation(ctx, running_ingest_state):
    state_in = dataclasses.replace(running_ingest_state, relations=set())

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.BlockedStatus("Missing database relation")
    assert container.plan.services[ServiceType.INGEST.value].startup == "disabled"
    assert container.plan.services[ServiceType.WEB.value].startup == "enabled"
    assert (
        container.service_statuses[ServiceType.INGEST.value] == ops.pebble.ServiceStatus.INACTIVE
    )
    assert container.service_statuses[ServiceType.WEB.value] == ops.pebble.ServiceStatus.ACTIVE
    # No database credentials remain in the plan.
    ingest = container.plan.to_dict()["services"][ServiceType.INGEST.value]
    assert "environment" not in ingest


@pytest.mark.parametrize("debug", [False, True])
def test_ingest_stand_in_does_not_depend_on_config(ctx, ready_state, debug):
    """Pebble restarts a service whose definition changed, even to stop it.

    Without a database the ingest service exits at once, so the definition used while it
    should not run is a stand-in that always starts. It must be the same on every pass, or
    a later change would restart it again. Its start is verified against a real Pebble
    daemon; the test Harness never restarts changed services.
    """
    state_in = dataclasses.replace(ready_state, relations=set(), config={"debug": debug})

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    ingest = state_out.get_container(CONTAINER_NAME).plan.to_dict()["services"][
        ServiceType.INGEST.value
    ]
    assert ingest["command"] == INGEST_PLACEHOLDER_COMMAND
    assert "environment" not in ingest
    assert ingest["startup"] == "disabled"


def test_ingest_is_stopped_when_database_is_not_ready(ctx, running_ingest_state):
    state_in = dataclasses.replace(running_ingest_state, relations={DATABASE_RELATION_NO_DATA})

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.WaitingStatus("Waiting for database")
    assert container.plan.services[ServiceType.INGEST.value].startup == "disabled"
    assert container.plan.services[ServiceType.WEB.value].startup == "enabled"
    assert (
        container.service_statuses[ServiceType.INGEST.value] == ops.pebble.ServiceStatus.INACTIVE
    )
    assert container.service_statuses[ServiceType.WEB.value] == ops.pebble.ServiceStatus.ACTIVE


def test_debug_uses_double_verbose(ctx, ready_state):
    state_in = dataclasses.replace(ready_state, config={"debug": True})

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    services = state_out.get_container(CONTAINER_NAME).plan.services
    assert services[ServiceType.WEB.value].command == WEB_COMMAND.rsplit(" ", 1)[0] + " -vv"
    assert services[ServiceType.INGEST.value].command == INGEST_COMMAND.rsplit(" ", 1)[0] + " -vv"


FAILED_MIGRATION_STATUS = testing.BlockedStatus("Database migration failed, see debug-log")


def _failing_migration_state(state):
    """Replace the migration of a ready state with one that fails."""
    container = dataclasses.replace(
        state.get_container(CONTAINER_NAME),
        execs={
            testing.Exec(
                command_prefix=MIGRATE_COMMAND,
                return_code=1,
                stderr="migration failed\n",
            ),
            version_exec(),
        },
    )
    return dataclasses.replace(state, containers={container})


def test_failed_migration_blocks_and_leaves_the_migrated_version_untouched(
    ctx, ready_state, mock_database
):
    state_out = ctx.run(ctx.on.config_changed(), _failing_migration_state(ready_state))

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == FAILED_MIGRATION_STATUS
    # The web service does not need the database, so it is still replanned into service.
    assert container.plan.services[ServiceType.WEB.value].startup == "enabled"
    assert container.service_statuses == {ServiceType.WEB.value: ops.pebble.ServiceStatus.ACTIVE}
    assert ServiceType.INGEST.value not in container.plan.services
    mock_database.connect.assert_not_called()
    mock_database.cursor.execute.assert_not_called()
    replica = state_out.get_relations(REPLICA_ENDPOINT)[0]
    assert "migrations-notice" not in replica.local_unit_data


def _migrate_calls(ctx):
    return [args for args in ctx.exec_history[CONTAINER_NAME] if args.command == MIGRATE_COMMAND]


def _without_replica_relation(state):
    replica = state.get_relations(REPLICA_ENDPOINT)[0]
    return dataclasses.replace(
        state,
        relations={relation for relation in state.relations if relation.id != replica.id},
    )


def test_leader_writes_the_migrated_version_with_schema_qualified_sql(
    ctx, ready_state, mock_database
):
    ctx.run(ctx.on.config_changed(), ready_state)

    statements = [call.args[0] for call in mock_database.cursor.execute.call_args_list]
    assert "CREATE SCHEMA IF NOT EXISTS ubuntu_insights_charm" in statements
    assert (
        "CREATE TABLE IF NOT EXISTS ubuntu_insights_charm.migrated_version "
        "(id SMALLINT PRIMARY KEY CHECK (id = 1), version TEXT NOT NULL)"
    ) in statements
    upsert = mock_database.cursor.execute.call_args_list[-1]
    assert "INSERT INTO ubuntu_insights_charm.migrated_version" in upsert.args[0]
    assert "ON CONFLICT (id) DO UPDATE" in upsert.args[0]
    assert upsert.args[1] == ("1.0.0",)
    mock_database.connection.commit.assert_called_once()
    mock_database.connection.rollback.assert_not_called()


def test_migrated_version_write_rolls_back_on_error(ctx, ready_state, mock_database):
    mock_database.cursor.execute.side_effect = psycopg.errors.InternalError("write failed")

    with pytest.raises(Exception, match="write failed"):
        ctx.run(ctx.on.config_changed(), ready_state)

    mock_database.connection.rollback.assert_called_once()
    mock_database.connection.commit.assert_not_called()


def test_migrated_version_write_connection_failure_waits_for_database_connection(
    ctx, ready_state, mock_database
):
    mock_database.connect.side_effect = psycopg.OperationalError("unreachable")

    state_out = ctx.run(ctx.on.config_changed(), ready_state)

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.WaitingStatus("Waiting for database connection")
    assert ServiceType.INGEST.value not in container.plan.services
    assert container.service_statuses == {ServiceType.WEB.value: ops.pebble.ServiceStatus.ACTIVE}
    assert mock_database.connect.call_count == 3
    replica = state_out.get_relations(REPLICA_ENDPOINT)[0]
    assert "migrations-notice" not in replica.local_unit_data
    assert len(state_out.deferred) == 1


def test_migrated_version_write_connection_failure_leaves_a_running_ingest_service_alone(
    ctx, running_ingest_state, mock_database
):
    real_stop = ops.Container.stop
    stopped = []

    def recording_stop(container, *service_names, **kwargs):
        stopped.extend(service_names)
        return real_stop(container, *service_names, **kwargs)

    mock_database.connect.side_effect = psycopg.OperationalError("unreachable")

    with patch.object(ops.Container, "stop", recording_stop):
        state_out = ctx.run(ctx.on.config_changed(), running_ingest_state)

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.WaitingStatus("Waiting for database connection")
    assert container.service_statuses[ServiceType.INGEST.value] == ops.pebble.ServiceStatus.ACTIVE
    assert stopped == []


def test_leader_writes_a_fresh_migrations_notice_on_every_reconcile(ctx, ready_state):
    existing_notice = str(uuid.uuid4())
    replica = dataclasses.replace(
        ready_state.get_relations(REPLICA_ENDPOINT)[0],
        local_unit_data={"migrations-notice": existing_notice},
    )
    state_in = dataclasses.replace(
        ready_state,
        relations={
            replica if relation.id == replica.id else relation
            for relation in ready_state.relations
        },
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    notice = state_out.get_relations(REPLICA_ENDPOINT)[0].local_unit_data["migrations-notice"]
    assert uuid.UUID(notice)
    assert notice != existing_notice


def test_leader_without_replica_relation_waits(ctx, ready_state, mock_database):
    state_in = _without_replica_relation(ready_state)

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.WaitingStatus("Waiting for replica relation")
    assert ServiceType.INGEST.value not in container.plan.services
    assert len(_migrate_calls(ctx)) == 1
    mock_database.connection.commit.assert_called_once()


def test_peer_relation_creation_resumes_a_leader_waiting_for_it(ctx, ready_state, mock_database):
    """On a single-unit application no other unit writes to the relation, so it reconciles."""
    state_out = ctx.run(ctx.on.config_changed(), _without_replica_relation(ready_state))
    assert state_out.unit_status == testing.WaitingStatus("Waiting for replica relation")

    replica = testing.PeerRelation(endpoint=REPLICA_ENDPOINT, interface="ubuntu-insights-replica")
    state_out = ctx.run(
        ctx.on.relation_created(replica),
        dataclasses.replace(state_out, relations=state_out.relations | {replica}),
    )

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.ActiveStatus()
    assert container.service_statuses[ServiceType.INGEST.value] == ops.pebble.ServiceStatus.ACTIVE
    assert uuid.UUID(state_out.get_relation(replica.id).local_unit_data["migrations-notice"])


def test_follower_does_not_need_the_replica_relation(ctx, ready_state, mock_database):
    mock_database.cursor.fetchone.return_value = ("1.0.0",)
    state_in = dataclasses.replace(_without_replica_relation(ready_state), leader=False)

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.ActiveStatus()
    assert container.service_statuses[ServiceType.INGEST.value] == ops.pebble.ServiceStatus.ACTIVE
    assert not _migrate_calls(ctx)


def test_followers_never_run_migrate(ctx, ready_state, mock_database):
    mock_database.cursor.fetchone.return_value = ("1.0.0",)

    ctx.run(ctx.on.config_changed(), dataclasses.replace(ready_state, leader=False))

    assert not _migrate_calls(ctx)


def test_follower_with_matching_migrated_version_starts_ingest(ctx, ready_state, mock_database):
    mock_database.cursor.fetchone.return_value = ("1.0.0",)

    state_out = ctx.run(ctx.on.config_changed(), dataclasses.replace(ready_state, leader=False))

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.ActiveStatus()
    assert container.service_statuses[ServiceType.INGEST.value] == ops.pebble.ServiceStatus.ACTIVE
    mock_database.cursor.execute.assert_called_once_with(
        "SELECT version FROM ubuntu_insights_charm.migrated_version WHERE id = 1"
    )
    assert not _migrate_calls(ctx)


@pytest.mark.parametrize(
    ("row", "error"),
    [
        pytest.param(("0.9.0",), None, id="mismatched-version"),
        pytest.param(None, None, id="missing-row"),
        pytest.param(None, psycopg.errors.UndefinedTable, id="missing-table"),
        pytest.param(None, psycopg.errors.InvalidSchemaName, id="missing-schema"),
    ],
)
def test_follower_without_a_current_migrated_version_waits(
    ctx, ready_state, mock_database, row, error
):
    mock_database.cursor.fetchone.return_value = row
    if error is not None:
        mock_database.cursor.execute.side_effect = error("missing")

    state_out = ctx.run(ctx.on.config_changed(), dataclasses.replace(ready_state, leader=False))

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.WaitingStatus("Waiting for leader to run migrations")
    assert ServiceType.INGEST.value not in container.plan.services
    assert not _migrate_calls(ctx)


def test_follower_without_a_current_migrated_version_leaves_running_ingest_alone(
    ctx, running_ingest_state, mock_database
):
    mock_database.cursor.fetchone.return_value = ("0.9.0",)

    state_out = ctx.run(
        ctx.on.config_changed(), dataclasses.replace(running_ingest_state, leader=False)
    )

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.WaitingStatus("Waiting for leader to run migrations")
    assert container.service_statuses[ServiceType.INGEST.value] == ops.pebble.ServiceStatus.ACTIVE
    assert not _migrate_calls(ctx)


def test_follower_database_connection_failure_waits_for_database_connection(
    ctx, ready_state, mock_database
):
    mock_database.connect.side_effect = psycopg.OperationalError("unreachable")

    state_out = ctx.run(ctx.on.config_changed(), dataclasses.replace(ready_state, leader=False))

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.WaitingStatus("Waiting for database connection")
    assert ServiceType.INGEST.value not in container.plan.services
    assert mock_database.connect.call_count == 3
    assert not _migrate_calls(ctx)
    assert len(state_out.deferred) == 1


def test_database_connection_recovery_is_retried_on_the_next_hook(ctx, ready_state, mock_database):
    """No event announces that the database is reachable again, so the failed one is deferred.

    The deferred handler runs before the next hook's event, which Juju guarantees with its
    periodic update-status. The charm does not observe update-status itself.
    """
    mock_database.connect.side_effect = psycopg.OperationalError("unreachable")
    state_out = ctx.run(ctx.on.config_changed(), dataclasses.replace(ready_state, leader=False))
    assert len(state_out.deferred) == 1

    mock_database.connect.side_effect = None
    mock_database.cursor.fetchone.return_value = ("1.0.0",)
    state_out = ctx.run(ctx.on.update_status(), state_out)

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.ActiveStatus()
    assert container.service_statuses[ServiceType.INGEST.value] == ops.pebble.ServiceStatus.ACTIVE
    assert state_out.deferred == []
    assert not _migrate_calls(ctx)


@pytest.mark.parametrize(
    "ingest_status", [ops.pebble.ServiceStatus.INACTIVE, ops.pebble.ServiceStatus.ACTIVE]
)
def test_ingest_keeps_its_state_while_migrations_are_gated(
    ctx, ready_state, mock_database, ingest_status
):
    """A replan starts every service with startup enabled, so a stopped ingest is stopped again.

    One that was running is left alone: the migrations ran at some point.
    """
    real_stop = ops.Container.stop
    stopped = []

    def recording_stop(container, *service_names, **kwargs):
        stopped.extend(service_names)
        return real_stop(container, *service_names, **kwargs)

    ingest_layer = ops.pebble.Layer(
        {
            "summary": "ubuntu-insights layer",
            "services": {
                ServiceType.INGEST.value: {
                    "override": "replace",
                    "summary": "ingest service",
                    "command": INGEST_COMMAND,
                    "startup": "enabled",
                },
            },
        }
    )
    container = dataclasses.replace(
        ready_state.get_container(CONTAINER_NAME),
        layers={"ubuntu-insights-server": ingest_layer},
        service_statuses={ServiceType.INGEST.value: ingest_status},
    )
    mock_database.cursor.fetchone.return_value = ("0.9.0",)
    state_in = dataclasses.replace(ready_state, containers={container}, leader=False)

    with patch.object(ops.Container, "stop", recording_stop):
        state_out = ctx.run(ctx.on.config_changed(), state_in)

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.WaitingStatus("Waiting for leader to run migrations")
    assert container.service_statuses[ServiceType.INGEST.value] == ingest_status
    assert container.plan.services[ServiceType.INGEST.value].startup == "enabled"
    assert container.service_statuses[ServiceType.WEB.value] == ops.pebble.ServiceStatus.ACTIVE
    expected_stops = [] if ingest_status == ops.pebble.ServiceStatus.ACTIVE else ["ingest-service"]
    assert stopped == expected_stops


def test_failed_migration_leaves_a_running_ingest_service_alone(ctx, running_ingest_state):
    """A running ingest service means the migrations ran at some point, so it is not stopped."""
    real_stop = ops.Container.stop
    stopped = []

    def recording_stop(container, *service_names, **kwargs):
        stopped.extend(service_names)
        return real_stop(container, *service_names, **kwargs)

    with patch.object(ops.Container, "stop", recording_stop):
        state_out = ctx.run(
            ctx.on.config_changed(), _failing_migration_state(running_ingest_state)
        )

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == FAILED_MIGRATION_STATUS
    assert container.service_statuses[ServiceType.INGEST.value] == ops.pebble.ServiceStatus.ACTIVE
    assert stopped == []


def test_timed_out_migration_blocks(ctx, ready_state):
    real_exec = ops.Container.exec

    def fake_exec(container, *args, **kwargs):
        if args and args[0] == MIGRATE_COMMAND:
            raise ops.pebble.TimeoutError("timed out")
        return real_exec(container, *args, **kwargs)

    with patch.object(ops.Container, "exec", fake_exec):
        state_out = ctx.run(ctx.on.config_changed(), ready_state)

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == FAILED_MIGRATION_STATUS
    assert container.service_statuses == {ServiceType.WEB.value: ops.pebble.ServiceStatus.ACTIVE}


def test_pebble_connection_error_after_the_pebble_check_waits(ctx, ready_state):
    real_exec = ops.Container.exec

    def fake_exec(container, *args, **kwargs):
        if args and args[0] == MIGRATE_COMMAND:
            raise ops.pebble.ConnectionError("connection lost")
        return real_exec(container, *args, **kwargs)

    with patch.object(ops.Container, "exec", fake_exec):
        state_out = ctx.run(ctx.on.config_changed(), ready_state)

    assert state_out.unit_status == testing.WaitingStatus("Waiting for Pebble")


def test_workload_version_is_set_while_ingest_is_disabled(ctx, ready_state):
    state_in = dataclasses.replace(ready_state, relations=set())

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.workload_version == "1.0.0"
    assert state_out.unit_status == testing.BlockedStatus("Missing database relation")


def test_workload_version_failure_waits_and_keeps_previous_version(ctx, ready_state, caplog):
    container = dataclasses.replace(
        ready_state.get_container(CONTAINER_NAME),
        execs={
            testing.Exec(command_prefix=MIGRATE_COMMAND, return_code=0),
            version_exec(return_code=1, stdout="", stderr="no version\n"),
        },
    )
    state_in = dataclasses.replace(ready_state, containers={container}, workload_version="0.9.0")

    with caplog.at_level(logging.WARNING):
        state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.workload_version == "0.9.0"
    assert state_out.unit_status == testing.WaitingStatus("Waiting for workload version")
    assert not any(args.command == MIGRATE_COMMAND for args in ctx.exec_history[CONTAINER_NAME])
    assert any("Unable to read the workload version" in r.message for r in caplog.records)


def test_relation_broken_stops_ingest_and_blocks(ctx, running_ingest_state):
    relation = next(iter(running_ingest_state.relations))

    state_out = ctx.run(ctx.on.relation_broken(relation), running_ingest_state)

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.BlockedStatus("Missing database relation")
    assert (
        container.service_statuses[ServiceType.INGEST.value] == ops.pebble.ServiceStatus.INACTIVE
    )
    assert container.service_statuses[ServiceType.WEB.value] == ops.pebble.ServiceStatus.ACTIVE
    assert container.plan.services[ServiceType.WEB.value].startup == "enabled"


def test_no_storage_waits_and_adds_no_layer(ctx, ready_state):
    state_in = dataclasses.replace(ready_state, storages=set())

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.WaitingStatus("Waiting for reports-cache storage")
    assert container.layers == {}


def test_storage_attachment_resumes_a_unit_waiting_for_storage(ctx, ready_state):
    """No other event is guaranteed after the storage is attached, so it reconciles."""
    state_out = ctx.run(ctx.on.config_changed(), dataclasses.replace(ready_state, storages=set()))
    assert state_out.unit_status == testing.WaitingStatus("Waiting for reports-cache storage")

    storage = testing.Storage("reports-cache")
    state_out = ctx.run(
        ctx.on.storage_attached(storage),
        dataclasses.replace(state_out, storages={storage}),
    )

    container = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.ActiveStatus()
    assert container.service_statuses[ServiceType.INGEST.value] == ops.pebble.ServiceStatus.ACTIVE


def test_unreachable_pebble_waits(ctx, ready_state):
    container = dataclasses.replace(ready_state.get_container(CONTAINER_NAME), can_connect=False)
    state_in = dataclasses.replace(ready_state, containers={container})

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.unit_status == testing.WaitingStatus("Waiting for Pebble")
    assert state_out.get_container(CONTAINER_NAME).layers == {}


def test_invalid_config_blocks_when_pebble_is_unreachable(ctx, ready_state):
    container = dataclasses.replace(ready_state.get_container(CONTAINER_NAME), can_connect=False)
    state_in = dataclasses.replace(
        ready_state,
        containers={container},
        config={"external-hostname": "Not_A_Hostname"},
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.unit_status == testing.BlockedStatus("Invalid config: external-hostname")


def test_port_and_route_are_published_without_storage(ctx, ready_state):
    route = NGINX_ROUTE_RELATION
    state_in = dataclasses.replace(
        ready_state,
        storages=set(),
        relations=ready_state.relations | {route},
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.unit_status == testing.WaitingStatus("Waiting for reports-cache storage")
    assert state_out.opened_ports == {testing.TCPPort(WEB_PORT)}
    assert state_out.get_relation(route.id).local_app_data["service-name"] == APP_NAME


def test_ports_are_opened(ctx, ready_state):
    state_out = ctx.run(ctx.on.config_changed(), ready_state)

    assert state_out.opened_ports == {testing.TCPPort(WEB_PORT)}


def test_nginx_route_uses_external_hostname(ctx, ready_state):
    route = NGINX_ROUTE_RELATION
    state_in = dataclasses.replace(
        ready_state,
        config={"external-hostname": "insights.example.com"},
        relations=ready_state.relations | {route},
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    app_data = state_out.get_relation(route.id).local_app_data
    assert app_data["service-hostname"] == "insights.example.com"
    assert app_data["service-name"] == APP_NAME
    assert app_data["service-port"] == str(WEB_PORT)


def test_nginx_route_defaults_to_app_name(ctx, ready_state):
    route = NGINX_ROUTE_RELATION
    state_in = dataclasses.replace(
        ready_state,
        relations=ready_state.relations | {route},
    )

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.get_relation(route.id).local_app_data["service-hostname"] == APP_NAME
