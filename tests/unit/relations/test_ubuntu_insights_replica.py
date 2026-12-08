# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Tests for the replica relation's migration wake-up."""

import uuid
from unittest.mock import MagicMock

import pytest

from exceptions import UbuntuInsightsWaitingStatusException
from relations.ubuntu_insights_replica import UbuntuInsightsReplica


def _replica_with_relation():
    charm = MagicMock()
    relation = MagicMock()
    charm.model.get_relation.return_value = relation
    return UbuntuInsightsReplica(charm), charm, relation


def _notify_and_read_notice(replica, relation):
    data = relation.data.__getitem__.return_value
    replica.notify_migrated()
    return data.__setitem__.call_args.args


def test_notify_migrated_writes_a_uuid_to_the_unit_databag():
    replica, charm, relation = _replica_with_relation()

    key, value = _notify_and_read_notice(replica, relation)

    relation.data.__getitem__.assert_called_with(charm.unit)
    assert key == "migrations-notice"
    assert uuid.UUID(value)


def test_notify_migrated_writes_a_new_uuid_each_time():
    replica, _, relation = _replica_with_relation()

    _, first = _notify_and_read_notice(replica, relation)
    _, second = _notify_and_read_notice(replica, relation)

    assert first != second


def test_notify_migrated_without_the_replica_relation_waits():
    replica, charm, _ = _replica_with_relation()
    charm.model.get_relation.return_value = None

    with pytest.raises(UbuntuInsightsWaitingStatusException, match="Waiting for replica relation"):
        replica.notify_migrated()
