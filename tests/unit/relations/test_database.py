# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import contextlib
from dataclasses import FrozenInstanceError
from unittest.mock import MagicMock, PropertyMock, patch

import psycopg
import pytest
from ops.model import ModelError

from relations.database import DatabaseHandler, DBData


def test_dbdata_defaults():
    """Test that DBData defaults to empty strings."""
    db = DBData()
    assert db.host == ""
    assert db.port == ""
    assert db.user == ""
    assert db.password == ""
    assert db.db_name == ""


def test_dbdata_is_frozen():
    """Test that DBData instances cannot be modified."""
    db = DBData()
    with pytest.raises(FrozenInstanceError):
        db.host = "changed"


def test_get_relation_data_no_relation():
    """Test that get_relation_data returns empty DBData when no relation exists."""
    charm = MagicMock()
    handler = DatabaseHandler(charm, "database")
    handler.model.get_relation = MagicMock(return_value=None)
    assert handler.get_relation_data() == DBData()


@contextlib.contextmanager
def handler_with_mocked_relation(relation_data, relation_id=1):
    charm = MagicMock()
    handler = DatabaseHandler(charm, "database")
    handler.model.get_relation = MagicMock(return_value=True)
    with patch.object(
        type(handler.database), "relations", new_callable=PropertyMock
    ) as mock_relations:
        mock_relations.return_value = [MagicMock(id=relation_id)]
        handler.database.fetch_relation_data = MagicMock(return_value=relation_data)
        yield handler


def test_get_relation_data_no_endpoints():
    """Test that get_relation_data returns empty DBData when no endpoints are found."""
    with handler_with_mocked_relation({0: {}, 1: {"endpoints": ""}}, relation_id=0) as handler:
        assert handler.get_relation_data() == DBData()

    with handler_with_mocked_relation({1: {"endpoints": ""}}, relation_id=1) as handler:
        assert handler.get_relation_data() == DBData()


def test_get_relation_data_fetch_exception():
    """Test empty return when fetch_relation_data raises exception."""
    with handler_with_mocked_relation({}, relation_id=1) as handler:
        handler.database.fetch_relation_data = MagicMock(
            side_effect=ModelError("permission denied")
        )
        assert handler.get_relation_data() == DBData()


def test_get_relation_data_malformed_endpoint():
    """Test that get_relation_data returns empty DBData when endpoints are malformed."""
    with handler_with_mocked_relation({1: {"endpoints": "badendpoint"}}, relation_id=1) as handler:
        assert handler.get_relation_data() == DBData()


def test_get_relation_data_missing_fields():
    with handler_with_mocked_relation(
        {
            1: {
                "endpoints": "host:1234",
                "username": None,
                "password": None,
                "database": None,
            }
        },
        relation_id=1,
    ) as handler:
        assert handler.get_relation_data() == DBData()


def test_get_relation_data_valid():
    """Test that get_relation_data returns valid DBData when all fields are present and valid."""
    with handler_with_mocked_relation(
        {
            1: {
                "endpoints": "host:1234",
                "username": "user",
                "password": "pass",
                "database": "db",
            }
        },
        relation_id=1,
    ) as handler:
        db = handler.get_relation_data()
        assert db.host == "host"
        assert db.port == "1234"
        assert db.user == "user"
        assert db.password == "pass"
        assert db.db_name == "db"


def test_is_relation_ready_true():
    """Test that is_relation_ready returns True when relation data is valid."""
    charm = MagicMock()
    handler = DatabaseHandler(charm, "database")
    handler.get_relation_data = MagicMock(return_value=DBData(host="host"))
    assert handler.is_relation_ready() is True


def test_is_relation_ready_false():
    """Test that is_relation_ready returns False when relation data is not valid."""
    charm = MagicMock()
    handler = DatabaseHandler(charm, "database")
    handler.get_relation_data = MagicMock(return_value=DBData(host=""))
    assert handler.is_relation_ready() is False


def _handler_with_data() -> DatabaseHandler:
    charm = MagicMock()
    handler = DatabaseHandler(charm, "database")
    handler.get_relation_data = MagicMock(
        return_value=DBData(
            host="host",
            port="1234",
            user="user",
            password="pass",
            db_name="db",
        )
    )
    return handler


def test_connect_uses_the_relation_data_and_connect_timeout(mock_database):
    """Test that connect opens the relation's database with a bounded connect timeout."""
    handler = _handler_with_data()

    with handler.connect() as connection:
        assert connection is mock_database.connection

    mock_database.connect.assert_called_once_with(
        host="host",
        port="1234",
        user="user",
        password="pass",
        dbname="db",
        connect_timeout=5,
    )
    mock_database.connection.close.assert_called_once()


def test_connect_retries_a_failed_connection(mock_database):
    """Test that connect retries the connection attempt."""
    handler = _handler_with_data()
    mock_database.connect.side_effect = [
        psycopg.OperationalError("not ready"),
        mock_database.connection,
    ]

    with handler.connect() as connection:
        assert connection is mock_database.connection

    assert mock_database.connect.call_count == 2


def test_connect_reraises_operational_error_after_the_last_attempt(mock_database):
    """Test that connect re-raises the connection error after retries run out."""
    handler = _handler_with_data()
    mock_database.connect.side_effect = psycopg.OperationalError("unreachable")

    with pytest.raises(psycopg.OperationalError, match="unreachable"):
        with handler.connect():
            pass

    assert mock_database.connect.call_count == 3


def test_connect_closes_the_connection_when_the_body_raises(mock_database):
    """Test that connect closes the connection even when the caller's body fails."""
    handler = _handler_with_data()

    with pytest.raises(RuntimeError, match="body failed"):
        with handler.connect():
            raise RuntimeError("body failed")

    mock_database.connection.close.assert_called_once()


def test_connect_does_not_retry_errors_from_the_body(mock_database):
    """Test that only the connection attempt is retried, not the caller's body."""
    handler = _handler_with_data()

    with pytest.raises(psycopg.OperationalError, match="query failed"):
        with handler.connect():
            raise psycopg.OperationalError("query failed")

    assert mock_database.connect.call_count == 1
