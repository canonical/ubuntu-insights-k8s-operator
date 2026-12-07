# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.
#
# Learn more about testing at: https://juju.is/docs/sdk/testing


import dataclasses
import json
from enum import Enum
from unittest.mock import patch

import ops
import pytest
from ops import testing

from charm import (
    CONTAINER_NAME,
    INGEST_ALLOWLIST_PATH,
    INGEST_PROMETHEUS_PORT,
    WEB_ALLOWLIST_PATH,
    WEB_PORT,
    WEB_PROMETHEUS_PORT,
    UbuntuInsightsCharm,
)


class ServiceType(Enum):
    """Enum for service types."""

    WEB = "web-service"
    INGEST = "ingest-service"


REPORTS_CACHE_MOUNT_LOCATION = "/var/lib/ubuntu-insights/"
APP_NAME = "ubuntu-insights-server-k8s"
NGINX_ROUTE_RELATION = testing.Relation(endpoint="nginx-route", interface="nginx-route")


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


def test_leader_elected_triggers_migrations():
    ctx = testing.Context(UbuntuInsightsCharm)
    container = testing.Container(name=CONTAINER_NAME)
    restart_relation = testing.PeerRelation(endpoint="restart")

    with patch.object(UbuntuInsightsCharm, "_execute_migrations") as execute_migrations:
        ctx.run(
            ctx.on.leader_elected(),
            testing.State(containers={container}, relations={restart_relation}, leader=True),
        )

    execute_migrations.assert_called_once()


def test_pebble_layer():
    ctx = testing.Context(UbuntuInsightsCharm)
    container = testing.Container(name=CONTAINER_NAME, can_connect=True)
    state_in = testing.State(
        containers={container},
        leader=True,
    )
    with patch.object(UbuntuInsightsCharm, "_execute_migrations") as execute_migrations:
        state_out = ctx.run(ctx.on.pebble_ready(container), state_in)
        execute_migrations.assert_called_once()

    expected_plan = {
        "services": {
            ServiceType.WEB.value: {
                "override": "replace",
                "summary": "web service",
                "command": (
                    f"/bin/ubuntu-insights-web-service "
                    f"{WEB_ALLOWLIST_PATH} "
                    f"--listen-port=8080 "
                    f"--reports-dir={REPORTS_CACHE_MOUNT_LOCATION} "
                    f"--metrics-port={WEB_PROMETHEUS_PORT} "
                    "--json-logs "
                    "-v"
                ),
                "startup": "enabled",
            },
            ServiceType.INGEST.value: {
                "override": "replace",
                "summary": "ingest service",
                "command": (
                    f"/bin/ubuntu-insights-ingest-service "
                    f"{INGEST_ALLOWLIST_PATH} "
                    f"--reports-dir={REPORTS_CACHE_MOUNT_LOCATION} "
                    f"--metrics-port={INGEST_PROMETHEUS_PORT} "
                    f"--json-logs "
                    "-v"
                ),
                "startup": "disabled",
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

    assert state_out.get_container(container.name).plan == expected_plan

    assert (
        state_out.get_container(container.name).service_statuses[ServiceType.WEB.value]
        == ops.pebble.ServiceStatus.ACTIVE
    )

    # Ingest should be disabled as there isn't a database relation yet
    assert ServiceType.INGEST.value not in state_out.get_container(container.name).service_statuses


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


def test_relation_data():
    ctx = testing.Context(UbuntuInsightsCharm)
    relation = testing.Relation(
        endpoint="database",
        interface="postgresql_client",
        remote_app_name="postgresql-k8s",
        remote_app_data={
            "endpoints": "example.com:5432",
            "username": "foo",
            "password": "bar",
            "database": "insights",
        },
    )
    container = testing.Container(name=CONTAINER_NAME, can_connect=True)
    state_in = testing.State(
        containers={container},
        relations={relation},
        leader=True,
    )

    state_out = ctx.run(ctx.on.relation_changed(relation), state_in)

    assert state_out.get_container(container.name).layers[container.name].services[
        ServiceType.INGEST.value
    ].environment == {
        "UBUNTU_INSIGHTS_INGEST_SERVICE_DBCONFIG_HOST": "example.com",
        "UBUNTU_INSIGHTS_INGEST_SERVICE_DBCONFIG_PORT": "5432",
        "UBUNTU_INSIGHTS_INGEST_SERVICE_DBCONFIG_USER": "foo",
        "UBUNTU_INSIGHTS_INGEST_SERVICE_DBCONFIG_PASSWORD": "bar",
        "UBUNTU_INSIGHTS_INGEST_SERVICE_DBCONFIG_DBNAME": "insights",
    }


def test_database_relation_broken():
    ctx = testing.Context(UbuntuInsightsCharm)
    relation = testing.Relation(
        endpoint="database",
        interface="postgresql_client",
        remote_app_name="postgresql-k8s",
    )
    container = testing.Container(name=CONTAINER_NAME, can_connect=True)
    state_in = testing.State(
        containers={container},
        relations={relation},
        leader=True,
    )

    state_out = ctx.run(ctx.on.relation_broken(relation), state_in)

    assert state_out.unit_status == testing.BlockedStatus("Waiting for database relation")


def test_no_database_blocked():
    ctx = testing.Context(UbuntuInsightsCharm)
    container = testing.Container(name=CONTAINER_NAME, can_connect=True)
    state_in = testing.State(
        containers={container},
        leader=True,
    )

    state_out = ctx.run(ctx.on.collect_unit_status(), state_in)

    assert state_out.unit_status == testing.BlockedStatus("Waiting for database relation")


def test_storage_attached():
    ctx = testing.Context(UbuntuInsightsCharm)
    storage = testing.Storage("reports-cache")
    container = testing.Container(name=CONTAINER_NAME, can_connect=True)

    state_in = testing.State(
        containers={container},
        storages={storage},
        leader=True,
    )

    state_out = ctx.run(ctx.on.storage_attached(storage), state_in)

    assert state_out.get_container(container.name).layers[container.name].services[
        ServiceType.WEB.value
    ].command == (
        f"/bin/ubuntu-insights-web-service "
        f"{WEB_ALLOWLIST_PATH} "
        "--listen-port=8080 "
        f"--reports-dir={REPORTS_CACHE_MOUNT_LOCATION} "
        f"--metrics-port={WEB_PROMETHEUS_PORT} "
        f"--json-logs "
        "-v"
    )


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
