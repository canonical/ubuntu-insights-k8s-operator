# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Charm configuration model and loader."""

import logging
import re
import typing

import ops
import pydantic

from exceptions import CharmConfigInvalidError

logger = logging.getLogger(__name__)

# Kubernetes RFC 1123 hostname rule, from nginx-ingress-integrator's ingress_definition.py:
# https://github.com/canonical/nginx-ingress-integrator-operator/blob/4ab533847dac3b0711898fa9405ce5b7e1d8006f/src/ingress_definition.py#L441-L478
_HOSTNAME_PATTERN = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")


class CharmConfig(pydantic.BaseModel):
    """Validated charm configuration."""

    model_config = pydantic.ConfigDict(frozen=True, extra="forbid", strict=True)

    web_apps: tuple[str, ...]
    ingest_apps: tuple[str, ...]
    web_legacy: bool
    ingest_legacy: bool
    debug: bool
    external_hostname: str = pydantic.Field(max_length=253)

    @pydantic.field_validator("web_apps", "ingest_apps", mode="before")
    @classmethod
    def _parse_apps(cls, value: typing.Any) -> typing.Any:
        """Split a comma-separated app list, dropping blanks and duplicates."""
        if not isinstance(value, str):
            return value
        return tuple(dict.fromkeys(item.strip() for item in value.split(",") if item.strip()))

    @pydantic.field_validator("external_hostname")
    @classmethod
    def _validate_external_hostname(cls, value: str) -> str:
        """Reject hostnames that the nginx ingress rule does not allow."""
        if value and not _HOSTNAME_PATTERN.fullmatch(value):
            raise ValueError("must be a valid hostname")
        return value


def load_charm_config(charm: ops.CharmBase) -> CharmConfig:
    """Load and validate the charm configuration.

    Args:
        charm: The charm whose configuration to load.

    Raises:
        CharmConfigInvalidError: If any configuration option is invalid.
    """
    try:
        return charm.load_config(CharmConfig, errors="raise")
    except pydantic.ValidationError as exc:
        errors = exc.errors(include_input=False, include_url=False, include_context=False)
        options: list[str] = []
        for err in errors:
            option = str(err["loc"][0]).replace("_", "-")
            logger.error("%s: %s", option, err["msg"])
            # Deduplicate the option names, keeping their order.
            if option not in options:
                options.append(option)
        raise CharmConfigInvalidError(f"Invalid config: {', '.join(options)}") from exc
