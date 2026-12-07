# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.

import pytest
from ops import BlockedStatus, WaitingStatus

from exceptions import (
    CharmConfigInvalidError,
    UbuntuInsightsBlockedStatusException,
    UbuntuInsightsStatusException,
    UbuntuInsightsWaitingStatusException,
)


def test_base_status_exception_cannot_be_instantiated():
    with pytest.raises(TypeError):
        UbuntuInsightsStatusException("reconcile stopped")


@pytest.mark.parametrize(
    ("exception_class", "status_class"),
    [
        (UbuntuInsightsBlockedStatusException, BlockedStatus),
        (UbuntuInsightsWaitingStatusException, WaitingStatus),
    ],
)
def test_status_exception_sets_matching_status(exception_class, status_class):
    message = "waiting for something"

    error = exception_class(message)

    assert type(error.status) is status_class
    assert error.status.message == message


def test_charm_config_invalid_error_keeps_message():
    message = "Invalid config: web-port, web-host"

    error = CharmConfigInvalidError(message)

    assert error.msg == message
    assert str(error) == message
