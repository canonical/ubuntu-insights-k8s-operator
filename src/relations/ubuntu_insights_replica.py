# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Replica relation coordination for database migrations."""

from collections.abc import Callable

import ops

from exceptions import UbuntuInsightsWaitingStatusException


class UbuntuInsightsReplica(ops.Object):
    """Coordinate database migrations through the replica relation."""

    RELATION_NAME = "ubuntu-insights-replica"
    MIGRATED_VERSION_KEY = "migrated-version"

    def __init__(self, charm: ops.CharmBase):
        """Initialize the replica relation coordinator.

        Args:
            charm: The parent charm.
        """
        super().__init__(charm, "ubuntu-insights-replica-observer")
        self._charm = charm

    def reconcile_migrations(
        self, workload_version: str, run_migrations: Callable[[], None]
    ) -> None:
        """Run migrations on the leader, or wait for their record on other units.

        Args:
            workload_version: The workload version running on this unit.
            run_migrations: Run the database migrations.

        Raises:
            UbuntuInsightsWaitingStatusException: If the replica relation is unavailable, or this
                unit is not the leader and its workload version has not been migrated yet.
        """
        if self._charm.unit.is_leader():
            run_migrations()
            app_data = self._relation().data[self._charm.app]
            app_data[self.MIGRATED_VERSION_KEY] = workload_version
            return

        app_data = self._relation().data[self._charm.app]
        if app_data.get(self.MIGRATED_VERSION_KEY) != workload_version:
            raise UbuntuInsightsWaitingStatusException("Waiting for leader to run migrations")

    def _relation(self) -> ops.Relation:
        """Return the replica relation.

        Raises:
            UbuntuInsightsWaitingStatusException: If the replica relation is unavailable.
        """
        relation = self._charm.model.get_relation(self.RELATION_NAME)
        if relation is None:
            raise UbuntuInsightsWaitingStatusException("Waiting for replica relation")
        return relation
