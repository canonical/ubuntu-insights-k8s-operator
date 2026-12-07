# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.

"""Shared input-state fixtures for the unit tests."""

import dataclasses

import ops
import pytest
from ops import testing

from charm import CONTAINER_NAME, MIGRATIONS_PATH, UbuntuInsightsCharm

DATABASE_RELATION = testing.Relation(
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

MIGRATE_COMMAND = ["/bin/ubuntu-insights-ingest-service", "migrate", MIGRATIONS_PATH]
VERSION_COMMAND = ["/bin/ubuntu-insights-web-service", "version"]


def _container(*execs: testing.Exec) -> testing.Container:
    return testing.Container(name=CONTAINER_NAME, can_connect=True, execs=execs)


@pytest.fixture
def ctx():
    context = testing.Context(UbuntuInsightsCharm)
    yield context
    context.close()


@pytest.fixture
def base_state():
    return testing.State(
        containers={_container()},
        storages={testing.Storage("reports-cache")},
    )


@pytest.fixture
def ready_state(base_state):
    container = dataclasses.replace(
        base_state.get_container(CONTAINER_NAME),
        execs={
            testing.Exec(command_prefix=MIGRATE_COMMAND, return_code=0),
            testing.Exec(
                command_prefix=VERSION_COMMAND,
                return_code=0,
                stdout="ubuntu-insights-web-service\t1.0.0\n",
            ),
        },
    )
    return dataclasses.replace(
        base_state,
        containers={container},
        relations={DATABASE_RELATION},
        leader=True,
    )


@pytest.fixture
def running_ingest_state(ready_state):
    container = dataclasses.replace(
        ready_state.get_container(CONTAINER_NAME),
        service_statuses={"ingest-service": ops.pebble.ServiceStatus.ACTIVE},
    )
    return dataclasses.replace(ready_state, containers={container})
