# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Shared input-state fixtures for the unit tests."""

import dataclasses
from unittest.mock import MagicMock, patch

import ops
import pytest
from ops import testing

from charm import CONTAINER_NAME, MIGRATIONS_PATH, UbuntuInsightsCharm
from relations.database import DatabaseHandler
from relations.ubuntu_insights_replica import UbuntuInsightsReplica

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

REPLICA_RELATION = testing.PeerRelation(
    endpoint=UbuntuInsightsReplica.RELATION_NAME, interface="ubuntu-insights-replica"
)

MIGRATE_COMMAND = ["/bin/ubuntu-insights-ingest-service", "migrate", MIGRATIONS_PATH]
VERSION_COMMAND = ["/bin/ubuntu-insights-web-service", "version"]
VERSION_OUTPUT = "ubuntu-insights-web-service\t1.0.0\n"


def version_exec(
    *, return_code: int = 0, stdout: str = VERSION_OUTPUT, stderr: str = ""
) -> testing.Exec:
    """Build the exec for the web service version command."""
    return testing.Exec(
        command_prefix=VERSION_COMMAND,
        return_code=return_code,
        stdout=stdout,
        stderr=stderr,
    )


def _container(*execs: testing.Exec) -> testing.Container:
    return testing.Container(name=CONTAINER_NAME, can_connect=True, execs=execs)


@dataclasses.dataclass
class MockDatabase:
    """The mocked psycopg boundary and the objects it hands to the charm."""

    connect: MagicMock
    connection: MagicMock
    cursor: MagicMock


@pytest.fixture(autouse=True)
def mock_database():
    """Replace psycopg's connection boundary for every unit test."""
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = None
    with (
        patch("psycopg.connect", return_value=connection) as connect,
        patch.object(DatabaseHandler._connect.retry, "sleep"),
    ):
        yield MockDatabase(connect=connect, connection=connection, cursor=cursor)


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
            version_exec(),
        },
    )
    return dataclasses.replace(
        base_state,
        containers={container},
        relations={DATABASE_RELATION, REPLICA_RELATION},
        leader=True,
    )


@pytest.fixture
def running_ingest_state(ready_state):
    container = dataclasses.replace(
        ready_state.get_container(CONTAINER_NAME),
        service_statuses={"ingest-service": ops.pebble.ServiceStatus.ACTIVE},
    )
    return dataclasses.replace(ready_state, containers={container})
