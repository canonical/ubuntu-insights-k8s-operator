#!/usr/bin/env python3
# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.

"""Go Charm entrypoint."""

import json
import logging
import typing
from enum import Enum

import ops
from charmlibs import pathops
from charms.data_platform_libs.v0.data_interfaces import (
    DatabaseCreatedEvent,
    DatabaseEndpointsChangedEvent,
)
from charms.grafana_k8s.v0.grafana_dashboard import GrafanaDashboardProvider
from charms.loki_k8s.v1.loki_push_api import LogForwarder
from charms.nginx_ingress_integrator.v0.nginx_route import require_nginx_route
from charms.prometheus_k8s.v0.prometheus_scrape import MetricsEndpointProvider
from charms.rolling_ops.v0.rollingops import RollingOpsManager

from exceptions import (
    CharmConfigInvalidError,
    UbuntuInsightsBlockedStatusException,
    UbuntuInsightsStatusException,
    UbuntuInsightsWaitingStatusException,
)
from relations.database import DatabaseHandler
from state import CharmConfig, load_charm_config

logger = logging.getLogger(__name__)


class ServiceType(Enum):
    """Enum for service types."""

    WEB = "web-service"
    INGEST = "ingest-service"


APP_NAME = "ubuntu-insights"
CONTAINER_NAME = "ubuntu-insights-server"
REPORTS_CACHE_NAME = "reports-cache"

WEB_PORT = 8080

WEB_ALLOWLIST_PATH = "/etc/ubuntu-insights-service/web-allowlist.json"
INGEST_ALLOWLIST_PATH = "/etc/ubuntu-insights-service/ingest-allowlist.json"
INGEST_DATABASE_NAME = "insights"

WEB_PROMETHEUS_PORT = 2112
INGEST_PROMETHEUS_PORT = 2113

DATABASE_RELATION_NAME = "database"

MIGRATIONS_PATH = "/usr/share/insights/migrations"

LEGACY_VERSIONS = (
    "18.04",
    "18.10",
    "20.04",
    "20.10",
    "21.04",
    "21.10",
    "22.04",
    "22.10",
    "23.04",
    "23.10",
    "24.04",
    "24.10",
    "25.04",
    "25.10",
    "26.04",
)


class UbuntuInsightsCharm(ops.CharmBase):
    """Go Charm service."""

    def __init__(self, *args: typing.Any) -> None:
        """Initialize the instance.

        Args:
            args: passthrough to CharmBase.
        """
        super().__init__(*args)

        self.container = self.unit.get_container(CONTAINER_NAME)

        self.framework.observe(self.on.start, self._on_pebble_ready)
        self.framework.observe(self.on.upgrade_charm, self._on_upgrade_charm)
        self.framework.observe(self.on.leader_elected, self._on_leader_elected)
        self.framework.observe(self.on.ubuntu_insights_server_pebble_ready, self._on_pebble_ready)
        self.framework.observe(self.on.config_changed, self._on_config_changed)

        self._init_relations()
        self._init_events()
        self._init_cos()

        # Rolling restarts
        self.restart_manager = RollingOpsManager(
            charm=self, relation="restart", callback=self._on_restart
        )

    def _init_relations(self):
        # The 'relation_name' comes from the 'charmcraft.yaml file'.
        self._database = DatabaseHandler(self, DATABASE_RELATION_NAME)

    def _init_events(self):
        self.framework.observe(
            self._database.database.on.database_created, self._on_database_created
        )
        self.framework.observe(
            self._database.database.on.endpoints_changed, self._on_database_endpoints_changed
        )
        self.framework.observe(
            self.on[DATABASE_RELATION_NAME].relation_broken,
            self._on_database_relation_broken,
        )

        self.framework.observe(
            self.on.reports_cache_storage_attached, self._on_storage_state_changed
        )
        self.framework.observe(
            self.on.reports_cache_storage_detaching, self._on_storage_state_changed
        )

    def _init_cos(self):
        self._logging = LogForwarder(self, relation_name="logging")
        self._metrics_endpoint = MetricsEndpointProvider(
            self,
            jobs=[
                {
                    "static_configs": [
                        {
                            "targets": [
                                f"*:{WEB_PROMETHEUS_PORT}",
                                f"*:{INGEST_PROMETHEUS_PORT}",
                            ]
                        }
                    ]
                }
            ],
        )
        self._grafana_dashboards = GrafanaDashboardProvider(
            self, relation_name="grafana-dashboard"
        )

    def _on_pebble_ready(self, event: ops.PebbleReadyEvent) -> None:
        self._reconcile(event)

    def _on_upgrade_charm(self, _: ops.EventBase) -> None:
        """Handle charm upgrade events."""
        assert type(self.restart_manager.name) is str
        self.on[self.restart_manager.name].acquire_lock.emit()

    def _on_leader_elected(self, event: ops.LeaderElectedEvent) -> None:
        self._reconcile(event)

    def _on_config_changed(self, event: ops.EventBase) -> None:
        """Handle configuration changes."""
        self._reconcile(event)

    def _reconcile(self, _: ops.EventBase) -> None:
        """Move the unit toward the desired workload state.

        Steps 1-3, 6-9 and 10 of the spec. Storage and Pebble reachability checks
        (steps 4 and 5) are added in ticket 25.
        """
        try:
            self.unit.set_ports(WEB_PORT)
            config = load_charm_config(self)
            self._require_nginx_route(config)
            self._check_storage()
            self._check_pebble()
            self._set_workload_version()
            self._write_allowlists(config)
            try:
                db_environment = self._check_database()
            except UbuntuInsightsStatusException:
                self._apply_layer(config, ingest_environment=None)
                raise
            self._apply_layer(config, ingest_environment=db_environment)
            if self.unit.is_leader():
                self._run_migrations(db_environment)
        except UbuntuInsightsStatusException as e:
            logger.info("Reconciliation process terminated early, status exception raised: %s", e)
            self.unit.status = e.status
            return
        except CharmConfigInvalidError as e:
            logger.info(
                "Reconciliation process terminated early, invalid charm configuration: %s", e
            )
            self.unit.status = ops.BlockedStatus(str(e))
            return
        except ops.pebble.ConnectionError as e:
            logger.info("Reconciliation process stopped early, Pebble unreachable: %s", e)
            self.unit.status = ops.WaitingStatus("Waiting for Pebble")
            return

        self.unit.status = ops.ActiveStatus()
        logger.info("Reconciliation process complete.")

    def _check_storage(self) -> None:
        """Raise a waiting status when the reports cache storage is not attached.

        Raises:
            UbuntuInsightsWaitingStatusException: If the storage is missing.
        """
        if not self.model.storages[REPORTS_CACHE_NAME]:
            raise UbuntuInsightsWaitingStatusException("Waiting for reports-cache storage")

    def _check_pebble(self) -> None:
        """Raise a waiting status when Pebble is unreachable.

        Raises:
            UbuntuInsightsWaitingStatusException: If Pebble cannot be reached.
        """
        if not self.container.can_connect():
            raise UbuntuInsightsWaitingStatusException("Waiting for Pebble")

    def _check_database(self) -> dict[str, str]:
        """Return the ingest database environment, or raise the matching status."""
        if self.model.get_relation(DATABASE_RELATION_NAME) is None:
            raise UbuntuInsightsBlockedStatusException("Missing database relation")

        db_data = self._database.get_relation_data()
        if not db_data.host:
            raise UbuntuInsightsWaitingStatusException("Waiting for database")

        key_prefix = "UBUNTU_INSIGHTS_INGEST_SERVICE_"
        return {
            f"{key_prefix}DBCONFIG_HOST": db_data.host,
            f"{key_prefix}DBCONFIG_PORT": db_data.port,
            f"{key_prefix}DBCONFIG_USER": db_data.user,
            f"{key_prefix}DBCONFIG_PASSWORD": db_data.password,
            f"{key_prefix}DBCONFIG_DBNAME": db_data.db_name,
        }

    def _run_migrations(self, db_environment: dict[str, str]) -> None:
        """Run the database migrations on the leader.

        Args:
            db_environment: The database environment for the ingest service.

        Raises:
            UbuntuInsightsBlockedStatusException: If the migration fails or times out.
        """
        logger.info("Running database migrations")
        try:
            process = self.container.exec(
                ["/bin/ubuntu-insights-ingest-service", "migrate", MIGRATIONS_PATH],
                environment=db_environment,
                timeout=120,
            )
            stdout, _ = process.wait_output()
        except ops.pebble.ExecError as e:
            logger.error("Database migration failed with exit code %d", e.exit_code)
            for line in (e.stderr or "").splitlines():
                logger.error("%s", line)
            raise UbuntuInsightsBlockedStatusException(
                "Database migration failed, see debug-log"
            ) from e
        except ops.pebble.TimeoutError as e:
            logger.error("Database migration timed out")
            raise UbuntuInsightsBlockedStatusException(
                "Database migration failed, see debug-log"
            ) from e

        for line in stdout.splitlines():
            logger.info("%s", line)
        logger.info("Database migrations completed")

    def _set_workload_version(self) -> None:
        """Read the workload version from the web service binary."""
        try:
            stdout, _ = self.container.exec(
                ["/bin/ubuntu-insights-web-service", "version"], timeout=10
            ).wait_output()
        except ops.pebble.Error as e:
            logger.warning("Unable to read the workload version: %s", e)
            return

        _, _, version = stdout.partition("\t")
        version = version.strip()
        if not version:
            logger.warning("Unable to parse the workload version from %r", stdout)
            return
        self.unit.set_workload_version(version)

    def _apply_layer(self, config: CharmConfig, ingest_environment: dict[str, str] | None) -> None:
        """Apply the Pebble layer and converge the services to its desired run state.

        Args:
            config: The validated charm configuration.
            ingest_environment: The ingest environment, or None when ingest is disabled.
        """
        debug = "-vv" if config.debug else "-v"
        web_command = " ".join(
            [
                "/bin/ubuntu-insights-web-service",
                WEB_ALLOWLIST_PATH,
                f"--listen-port={WEB_PORT}",
                f"--reports-dir={self.report_cache_path}",
                f"--metrics-port={WEB_PROMETHEUS_PORT}",
                "--json-logs",
                debug,
            ]
        ).strip()
        ingest_command = " ".join(
            [
                "/bin/ubuntu-insights-ingest-service",
                INGEST_ALLOWLIST_PATH,
                f"--reports-dir={self.report_cache_path}",
                f"--metrics-port={INGEST_PROMETHEUS_PORT}",
                "--json-logs",
                debug,
            ]
        ).strip()

        layer: ops.pebble.LayerDict = {
            "summary": f"{APP_NAME} layer",
            "description": "pebble config layer for Ubuntu Insights server services",
            "services": {
                ServiceType.WEB.value: {
                    "override": "replace",
                    "summary": "web service",
                    "command": web_command,
                    "startup": "enabled",
                },
                ServiceType.INGEST.value: {
                    "override": "replace",
                    "summary": "ingest service",
                    "command": ingest_command,
                    "startup": "enabled" if ingest_environment is not None else "disabled",
                    "environment": ingest_environment or {},
                },
            },
            "checks": {
                "web-service-ready": {
                    "override": "replace",
                    "level": "ready",
                    "http": {"url": f"http://localhost:{WEB_PORT}/version"},
                },
            },
        }

        self.container.add_layer(self.container.name, layer, combine=True)
        self.container.replan()
        if ingest_environment is None:
            plan = self.container.get_plan().services
            if (
                ServiceType.INGEST.value in plan
                and self.container.get_service(ServiceType.INGEST.value).is_running()
            ):
                self.container.stop(ServiceType.INGEST.value)

    @property
    def report_cache_path(self) -> str:
        """Path to the reports cache directory, from the charm metadata."""
        return self.framework.meta.containers[CONTAINER_NAME].mounts[REPORTS_CACHE_NAME].location

    def _on_database_created(self, event: DatabaseCreatedEvent) -> None:
        self._reconcile(event)

    def _on_database_endpoints_changed(self, event: DatabaseEndpointsChangedEvent) -> None:
        self._reconcile(event)

    def _on_database_relation_broken(self, event: ops.RelationBrokenEvent) -> None:
        """Handle the database relation being broken."""
        self._reconcile(event)

    def _on_restart(self, event: ops.EventBase) -> None:
        """Handle rolling restart requests."""
        self._on_config_changed(event)

    def _require_nginx_route(self, config: CharmConfig) -> None:
        require_nginx_route(
            charm=self,
            service_hostname=config.external_hostname or self.app.name,
            service_name=self.app.name,
            service_port=WEB_PORT,
            max_body_size=1,
        )

    def _write_allowlists(self, config: CharmConfig) -> None:
        """Write the allowlist files for the web and ingest services.

        Args:
            config: The validated charm configuration.
        """
        self._write_allowlist(
            service_type=ServiceType.WEB,
            path=WEB_ALLOWLIST_PATH,
            apps=config.web_apps,
            legacy=config.web_legacy,
        )
        self._write_allowlist(
            service_type=ServiceType.INGEST,
            path=INGEST_ALLOWLIST_PATH,
            apps=config.ingest_apps,
            legacy=config.ingest_legacy,
        )

    def _write_allowlist(
        self,
        service_type: ServiceType,
        path: str,
        apps: tuple[str, ...],
        legacy: bool,
    ) -> None:
        """Write one service's allowlist file when its contents change.

        Args:
            service_type: ServiceType enum specifying which service to write.
            path: The container path of the allowlist file.
            apps: The configured applications.
            legacy: Whether to append the legacy client versions.
        """
        allowlist = list(apps)
        if legacy:
            allowlist.extend(
                f"ubuntu-report/ubuntu/desktop/{version}" for version in LEGACY_VERSIONS
            )
        allowlist = list(dict.fromkeys(allowlist))
        if not allowlist:
            logger.warning("The %s service allowlist is empty", service_type.value)

        pathops.ensure_contents(
            path=pathops.ContainerPath(path, container=self.container),
            source=json.dumps({"allowList": allowlist}, indent=2),
        )
        logger.info("Written allowlist config for %s service to %s", service_type.value, path)

    def _on_storage_state_changed(self, event: ops.StorageEvent) -> None:
        if self.report_cache_path:
            self._on_config_changed(event)
            return

        # Storage is not available, stop the services.
        logger.critical("Reports cache storage is not available, stopping workloads.")
        self._stop_service(ServiceType.WEB)
        self._stop_service(ServiceType.INGEST)

    def _stop_service(self, service: ServiceType) -> None:
        """Stop a service in the container."""
        if (
            self.container.can_connect()
            and service.value in self.container.get_plan().services
            and self.container.get_service(service.value).is_running()
        ):
            logger.info("Stopping %s service", service.value)

            try:
                self.container.stop(service.value)
            except ops.pebble.APIError as e:
                logger.error("Failed to stop %s service: %s", service.value, e)


if __name__ == "__main__":
    ops.main(UbuntuInsightsCharm)
