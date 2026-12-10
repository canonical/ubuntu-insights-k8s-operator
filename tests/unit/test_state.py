# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import ops
import pydantic
import pytest
from ops import testing

from exceptions import CharmConfigInvalidError
from state import CharmConfig, load_charm_config

VALID_CONFIG = {
    "web_apps": "web",
    "ingest_apps": "ingest",
    "web_legacy": False,
    "ingest_legacy": False,
    "debug": False,
    "external_hostname": "",
}


def config(**overrides):
    return CharmConfig(**{**VALID_CONFIG, **overrides})


@pytest.mark.parametrize(
    ("option", "value", "expected"),
    [
        ("web_apps", "", ()),
        ("web_apps", "a,,b", ("a", "b")),
        ("web_apps", " a , b ", ("a", "b")),
        ("web_apps", "b,a,b,c,a", ("b", "a", "c")),
        ("ingest_apps", "", ()),
        ("ingest_apps", " a ,, b ,a", ("a", "b")),
    ],
)
def test_app_lists_are_normalised(option, value, expected):
    assert getattr(config(**{option: value}), option) == expected


@pytest.mark.parametrize(
    "value",
    ["", "example.com", "insights", "a-b.c-d", "1.2.3.4", "a" * 253],
)
def test_external_hostname_accepts_valid_values(value):
    assert config(external_hostname=value).external_hostname == value


@pytest.mark.parametrize(
    "value",
    ["Example.com", "-example.com", "example.com-"],
)
def test_external_hostname_rejects_invalid_values(value):
    with pytest.raises(pydantic.ValidationError):
        config(external_hostname=value)


def test_external_hostname_longer_than_253_characters_is_rejected():
    with pytest.raises(pydantic.ValidationError):
        config(external_hostname="a" * 254)


def test_unknown_option_is_rejected():
    with pytest.raises(pydantic.ValidationError) as exc_info:
        config(web_port=8080)

    errors = exc_info.value.errors()
    assert [error["type"] for error in errors] == ["extra_forbidden"]
    assert errors[0]["loc"] == ("web_port",)


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("web_apps", 1),
        ("web_legacy", 1),
        ("ingest_apps", 1),
        ("ingest_legacy", 1),
        ("debug", 0),
        ("external_hostname", 1),
    ],
)
def test_strict_types_reject_coercion(option, value):
    with pytest.raises(pydantic.ValidationError):
        config(**{option: value})


class ConfigCharm(ops.CharmBase):
    """Minimal charm that loads and validates the configuration."""

    def __init__(self, framework):
        super().__init__(framework)
        self.framework.observe(self.on.config_changed, self._on_config_changed)

    def _on_config_changed(self, _):
        load_charm_config(self)


def test_load_charm_config_names_invalid_options_without_input_values(monkeypatch):
    monkeypatch.setenv("SCENARIO_BARE_CHARM_ERRORS", "true")
    ctx = testing.Context(
        ConfigCharm,
        meta={"name": "config-charm"},
        # The options have no defaults, so leaving web-apps out of the state makes it
        # a second invalid option alongside the malformed hostname.
        config={
            "options": {
                "web-apps": {"type": "string"},
                "ingest-apps": {"type": "string"},
                "web-legacy": {"type": "boolean"},
                "ingest-legacy": {"type": "boolean"},
                "debug": {"type": "boolean"},
                "external-hostname": {"type": "string"},
            }
        },
    )
    state = testing.State(
        config={
            "ingest-apps": "ingest",
            "web-legacy": False,
            "ingest-legacy": False,
            "debug": False,
            "external-hostname": "Not_A_Hostname",
        }
    )

    with pytest.raises(CharmConfigInvalidError) as exc_info:
        ctx.run(ctx.on.config_changed(), state)

    assert exc_info.value.msg == "Invalid config: web-apps, external-hostname"
    assert "Not_A_Hostname" not in exc_info.value.msg
