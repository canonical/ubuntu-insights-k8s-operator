# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Status exceptions used to stop reconcile and report the reason."""

import ops


class UbuntuInsightsStatusException(Exception):  # noqa: N818
    """Signal an expected early termination of reconcile.

    The base class cannot be instantiated; subclasses supply the status type that
    reconcile assigns to the unit.

    Attributes:
        status: The status that reconcile assigns to the unit.
        defer: Whether reconcile defers the event it was handling. That retries the
            reconciliation when the next hook arrives, for conditions whose end does not
            emit an event of its own.
    """

    # This signals early termination of reconcile, not an error.
    _status_class: type[ops.StatusBase] = ops.StatusBase

    def __init__(self, message: str, *, defer: bool = False):
        """Initialize the exception and the status it carries.

        Args:
            message: The status message.
            defer: Whether reconcile defers the event it was handling.

        Raises:
            TypeError: If the base class is instantiated directly.
        """
        if self._status_class is ops.StatusBase:
            raise TypeError("instantiate a subclass")
        super().__init__(message)
        self.status = self._status_class(message)
        self.defer = defer


class UbuntuInsightsBlockedStatusException(UbuntuInsightsStatusException):
    """Same as :exc:`exceptions.UbuntuInsightsStatusException`, with a blocked status."""

    _status_class = ops.BlockedStatus


class UbuntuInsightsWaitingStatusException(UbuntuInsightsStatusException):
    """Same as :exc:`exceptions.UbuntuInsightsStatusException`, with a waiting status."""

    _status_class = ops.WaitingStatus


class CharmConfigInvalidError(Exception):
    """Raised when the charm configuration is invalid.

    Attributes:
        msg: Explanation of the error.
    """

    def __init__(self, msg: str):
        """Initialize the exception.

        Args:
            msg: Explanation of the error.
        """
        super().__init__(msg)
        self.msg = msg
