# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Replica relation wake-up after database migrations."""

import uuid

import ops

from exceptions import UbuntuInsightsWaitingStatusException


class UbuntuInsightsReplica(ops.Object):
    """Wake the other units through the replica relation after migrations."""

    RELATION_NAME = "ubuntu-insights-replica"
    MIGRATIONS_NOTICE_KEY = "migrations-notice"

    def __init__(self, charm: ops.CharmBase):
        """Initialize the replica relation notifier.

        Args:
            charm: The parent charm.
        """
        super().__init__(charm, "ubuntu-insights-replica-observer")
        self._charm = charm

    def notify_migrated(self) -> None:
        """Write a fresh wake-up value to this unit's databag.

        The value is never read. Changing it fires `relation-changed` on the other units,
        but not on the writing unit.

        Raises:
            UbuntuInsightsWaitingStatusException: If the replica relation is unavailable.
        """
        relation = self._relation()
        relation.data[self._charm.unit][self.MIGRATIONS_NOTICE_KEY] = str(uuid.uuid4())

    def _relation(self) -> ops.Relation:
        """Return the replica relation.

        Raises:
            UbuntuInsightsWaitingStatusException: If the replica relation is unavailable.
        """
        relation = self._charm.model.get_relation(self.RELATION_NAME)
        if relation is None:
            raise UbuntuInsightsWaitingStatusException("Waiting for replica relation")
        return relation
