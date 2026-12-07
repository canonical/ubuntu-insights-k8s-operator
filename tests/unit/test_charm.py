# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.
#
# Learn more about testing at: https://juju.is/docs/sdk/testing


import dataclasses
import json
import logging
from unittest.mock import patch

import ops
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
from tests.unit.conftest import MIGRATE_COMMAND, version_exec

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
        ("database_relation_changed", ops.RelationChangedEvent),
        ("database_relation_broken", ops.RelationBrokenEvent),
        ("nginx_route_relation_changed", ops.RelationChangedEvent),
        ("secret_changed", ops.SecretChangedEvent),
        ("database_created", DatabaseCreatedEvent),
        ("endpoints_changed", DatabaseEndpointsChangedEvent),
    }
    assert len(observed) == 11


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


def test_ready_state_converges_workload(ctx, ready_state):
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

    assert state_out.workload_version == "1.0.0"
    assert state_out.unit_status == testing.ActiveStatus()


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


def test_failed_migration_blocks_and_leaves_ingest_enabled(ctx, ready_state):
    container = dataclasses.replace(
        ready_state.get_container(CONTAINER_NAME),
        execs={
            testing.Exec(
                command_prefix=MIGRATE_COMMAND,
                return_code=1,
                stderr="migration failed\n",
            ),
            version_exec(),
        },
    )
    state_in = dataclasses.replace(ready_state, containers={container})

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    container_out = state_out.get_container(CONTAINER_NAME)
    assert state_out.unit_status == testing.BlockedStatus(
        "Database migration failed, see debug-log"
    )
    assert container_out.plan.services[ServiceType.INGEST.value].startup == "enabled"
    assert (
        container_out.service_statuses[ServiceType.INGEST.value] == ops.pebble.ServiceStatus.ACTIVE
    )


def test_timed_out_migration_blocks(ctx, ready_state):
    real_exec = ops.Container.exec

    def fake_exec(container, *args, **kwargs):
        if args and args[0] == MIGRATE_COMMAND:
            raise ops.pebble.TimeoutError("timed out")
        return real_exec(container, *args, **kwargs)

    with patch.object(ops.Container, "exec", fake_exec):
        state_out = ctx.run(ctx.on.config_changed(), ready_state)

    assert state_out.unit_status == testing.BlockedStatus(
        "Database migration failed, see debug-log"
    )


def test_pebble_connection_error_after_the_pebble_check_waits(ctx, ready_state):
    real_exec = ops.Container.exec

    def fake_exec(container, *args, **kwargs):
        if args and args[0] == MIGRATE_COMMAND:
            raise ops.pebble.ConnectionError("connection lost")
        return real_exec(container, *args, **kwargs)

    with patch.object(ops.Container, "exec", fake_exec):
        state_out = ctx.run(ctx.on.config_changed(), ready_state)

    assert state_out.unit_status == testing.WaitingStatus("Waiting for Pebble")


def test_non_leader_never_runs_migrations(ctx, ready_state):
    state_in = dataclasses.replace(ready_state, leader=False)

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.unit_status == testing.ActiveStatus()
    assert not any(args.command == MIGRATE_COMMAND for args in ctx.exec_history[CONTAINER_NAME])


def test_workload_version_is_set_while_ingest_is_disabled(ctx, ready_state):
    state_in = dataclasses.replace(ready_state, relations=set())

    state_out = ctx.run(ctx.on.config_changed(), state_in)

    assert state_out.workload_version == "1.0.0"
    assert state_out.unit_status == testing.BlockedStatus("Missing database relation")


def test_workload_version_failure_keeps_previous_version(ctx, ready_state, caplog):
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
    assert state_out.unit_status == testing.ActiveStatus()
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
