# SPDX-License-Identifier: MIT
# Copyright (c) 2021-2026
"""
Module for AioHomematicExceptions.

Public API of this module is defined by __all__.
"""

from collections.abc import Awaitable, Callable
from functools import wraps
import inspect
import logging
from typing import Any, Final, cast

_LOGGER: Final = logging.getLogger(__name__)


class BaseHomematicException(Exception):
    """aiohomematic base exception."""

    def __init__(self, name: str, *args: Any) -> None:
        """Initialize the AioHomematicException."""
        if args and isinstance(args[0], BaseException):
            self.name = args[0].__class__.__name__
            args = _reduce_args(args=args[0].args)
        else:
            self.name = name
        super().__init__(_reduce_args(args=args))


class ClientException(BaseHomematicException):
    """aiohomematic Client exception."""

    def __init__(self, *args: Any) -> None:
        """Initialize the ClientException."""
        super().__init__("ClientException", *args)


class ValueChangeException(ClientException):
    """JSON-RPC error of a ValueChange.* method; keeps the error code of the backend."""

    def __init__(self, *args: Any, code: int) -> None:
        """Initialize the ValueChangeException."""
        super().__init__(*args)
        self.name = "ValueChangeException"
        self.code = code


class UnsupportedException(BaseHomematicException):
    """aiohomematic unsupported exception."""

    def __init__(self, *args: Any) -> None:
        """Initialize the UnsupportedException."""
        super().__init__("UnsupportedException", *args)


class ValidationException(BaseHomematicException):
    """aiohomematic validation exception."""

    def __init__(self, *args: Any) -> None:
        """Initialize the ValidationException."""
        super().__init__("ValidationException", *args)


class NoConnectionException(BaseHomematicException):
    """aiohomematic NoConnectionException exception."""

    def __init__(self, *args: Any) -> None:
        """Initialize the NoConnection."""
        super().__init__("NoConnectionException", *args)


class CircuitBreakerOpenException(BaseHomematicException):
    """
    Exception raised when the circuit breaker is open.

    This exception is NOT retryable because the circuit breaker has its own
    recovery mechanism (transitions to HALF_OPEN after recovery_timeout).
    Retrying immediately would just waste resources.
    """

    def __init__(self, *args: Any) -> None:
        """Initialize the CircuitBreakerOpenException."""
        super().__init__("CircuitBreakerOpenException", *args)


class NoClientsException(BaseHomematicException):
    """aiohomematic NoClientsException exception."""

    def __init__(self, *args: Any) -> None:
        """Initialize the NoClientsException."""
        super().__init__("NoClientsException", *args)


class AuthFailure(BaseHomematicException):
    """aiohomematic AuthFailure exception."""

    def __init__(self, *args: Any) -> None:
        """Initialize the AuthFailure."""
        super().__init__("AuthFailure", *args)


class AioHomematicException(BaseHomematicException):
    """aiohomematic AioHomematicException exception."""

    def __init__(self, *args: Any) -> None:
        """Initialize the AioHomematicException."""
        super().__init__("AioHomematicException", *args)


class AioHomematicConfigException(BaseHomematicException):
    """aiohomematic AioHomematicConfigException exception."""

    def __init__(self, *args: Any) -> None:
        """Initialize the AioHomematicConfigException."""
        super().__init__("AioHomematicConfigException", *args)


class InternalBackendException(BaseHomematicException):
    """aiohomematic InternalBackendException exception."""

    def __init__(self, *args: Any) -> None:
        """Initialize the InternalBackendException."""
        super().__init__("InternalBackendException", *args)


class CommandSupersededError(BaseHomematicException):
    """Raised when a queued command is superseded by a higher-priority command."""

    def __init__(self, *args: Any) -> None:
        """Initialize the CommandSupersededError."""
        super().__init__("CommandSupersededError", *args)


class DescriptionNotFoundException(BaseHomematicException):
    """Exception raised when a device/channel description is not found in the cache."""

    def __init__(self, *args: Any) -> None:
        """Initialize the DescriptionNotFoundException."""
        super().__init__("DescriptionNotFoundException", *args)


def _reduce_args(*, args: tuple[Any, ...]) -> tuple[Any, ...] | Any:
    """Return the first arg, if there is only one arg."""
    return args[0] if len(args) == 1 else args


def log_exception[**P, R](
    *,
    exc_type: type[BaseException],
    logger: logging.Logger = _LOGGER,
    level: int = logging.ERROR,
    extra_msg: str = "",
    re_raise: bool = False,
    exc_return: Any = None,
) -> Callable[[Callable[P, R | Awaitable[R]]], Callable[P, R | Awaitable[R]]]:
    """Decorate methods for exception logging."""

    def decorator_log_exception(
        func: Callable[P, R | Awaitable[R]],
    ) -> Callable[P, R | Awaitable[R]]:
        """Decorate log exception method."""
        function_name = func.__name__

        @wraps(func)
        async def async_wrapper_log_exception(*args: P.args, **kwargs: P.kwargs) -> R:
            """Wrap async methods."""
            try:
                return_value = cast(R, await func(*args, **kwargs))  # type: ignore[misc]
            except exc_type as exc:
                message = (
                    f"{function_name.upper()} failed: {exc_type.__name__} [{_reduce_args(args=exc.args)}] {extra_msg}"
                )
                logger.log(level, message)
                if re_raise:
                    raise
                return cast(R, exc_return)
            return return_value

        @wraps(func)
        def wrapper_log_exception(*args: P.args, **kwargs: P.kwargs) -> R:
            """Wrap sync methods."""
            return cast(R, func(*args, **kwargs))

        if inspect.iscoroutinefunction(func):
            return async_wrapper_log_exception
        return wrapper_log_exception

    return decorator_log_exception


# Define public API for this module
__all__ = tuple(
    sorted(
        name
        for name, obj in globals().items()
        if not name.startswith("_")
        and (name.isupper() or inspect.isclass(obj) or inspect.isfunction(obj))
        and getattr(obj, "__module__", __name__) == __name__
    )
)
