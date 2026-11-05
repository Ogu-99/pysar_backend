"""Exchange JSON-RPC 2.0 messages over text streams.

Server reads one request per line and dispatches named parameters. Batch requests are unsupported.
Notifications from worker threads share the output lock. A job's start response is sent before its progress messages.
"""

import inspect
import json
import math
import sys
import threading
import traceback
from collections.abc import Callable, Iterable, Mapping
from typing import Any, TextIO

from pysar_core.errors import ArgumentError, PysarCoreError

VERSION = "2.0"
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


REQUEST_FAILED = -32000

Method = Callable[..., Any]


class Server:
    """Dispatch requests and serialize responses with thread-safe notification writes."""

    def __init__(self, methods: Mapping[str, Method], output: TextIO) -> None:
        self.methods = methods

        self.on_close: Callable[[], None] | None = None
        self._output = output

        self._lock = threading.RLock()

    def serve(self, lines: Iterable[str]) -> None:
        """Read requests until the input iterable ends. Blank lines are ignored."""
        for line in lines:
            if not line.strip():
                continue

            with self._lock:
                response = self.handle(line)
                if response is not None:
                    self._respond(response)

    def close(self) -> None:
        if self.on_close is not None:
            self.on_close()

    def handle(self, line: str) -> dict[str, Any] | None:
        """Dispatch one JSON request. Return None for a notification."""
        try:
            request = json.loads(line, parse_constant=_invalid_constant, parse_float=_finite_float)
        except json.JSONDecodeError as error:
            return _response(None, error=_error(PARSE_ERROR, f"cannot parse JSON at column {error.colno}: {error.msg}"))
        except ValueError as error:
            return _response(None, error=_error(PARSE_ERROR, str(error)))

        if not isinstance(request, dict):
            return _response(None, error=_error(INVALID_REQUEST, f"expected a request object, got {request!r}"))

        identifier = request.get("id")
        if identifier is not None and type(identifier) not in (int, float, str):
            return _response(
                None, error=_error(INVALID_REQUEST, f"expected a string or numeric id, got {identifier!r}")
            )

        method = request.get("method")
        params = request.get("params", {})
        if request.get("jsonrpc") != VERSION:
            invalid = _error(INVALID_REQUEST, f"expected jsonrpc {VERSION!r}, got {request.get('jsonrpc')!r}")
            return _response(identifier, error=invalid)
        if not isinstance(method, str):
            invalid = _error(INVALID_REQUEST, f"expected a method name, got {method!r}")
            return _response(identifier, error=invalid)

        try:
            result = self._call(method, params)
        except _Failed as failure:
            outcome = {"error": failure.error}
        else:
            outcome = {"result": result}

        return None if "id" not in request else _response(identifier, **outcome)

    def notify(self, method: str, params: dict[str, Any]) -> None:
        """Send one notification.

        Raises:
            TypeError: If a parameter cannot be encoded as JSON.
            ValueError: If a parameter contains NaN or infinity.
        """
        self._send(_encode({"jsonrpc": VERSION, "method": method, "params": params}))

    def _call(self, name: str, params: object) -> Any:
        method = self.methods.get(name)
        if method is None:
            raise _Failed(_error(METHOD_NOT_FOUND, f"no method named {name!r}"))

        if not isinstance(params, dict):
            raise _Failed(_error(INVALID_PARAMS, f"method {name!r} requires named parameters, got {params!r}"))

        try:
            inspect.signature(method).bind(**params)
        except TypeError as error:
            raise _Failed(_error(INVALID_PARAMS, str(error))) from error

        try:
            return method(**params)
        except Exception as error:
            raise _Failed(error_of(error)) from error

    def _respond(self, response: dict[str, Any]) -> None:
        try:
            text = _encode(response)
        except (TypeError, ValueError) as error:
            traceback.print_exc(file=sys.stderr)
            failure = _error(INTERNAL_ERROR, f"cannot encode result as JSON: {type(error).__name__}")
            text = _encode(_response(response.get("id"), error=failure))

        self._send(text)

    def _send(self, text: str) -> None:
        with self._lock:
            self._output.write(text + "\n")
            self._output.flush()


def error_of(error: Exception) -> dict[str, Any]:
    """Map an exception to the protocol error code and its Python type name.

    Unexpected host errors also print their traceback to standard error.
    """
    data = {"type": type(error).__name__}
    if isinstance(error, ArgumentError):
        return _error(INVALID_PARAMS, str(error), data)

    if isinstance(error, PysarCoreError | OSError):
        return _error(REQUEST_FAILED, str(error), data)

    traceback.print_exception(error, file=sys.stderr)
    return _error(INTERNAL_ERROR, f"host method raised {type(error).__name__}", data)


class _Failed(Exception):
    """Carry a protocol error from method dispatch to response construction."""

    def __init__(self, error: dict[str, Any]) -> None:
        super().__init__(error["message"])
        self.error = error


def _error(code: int, message: str, data: object = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data

    return error


def _response(identifier: object, **outcome: Any) -> dict[str, Any]:
    return {"jsonrpc": VERSION, "id": identifier, **outcome}


def _encode(message: dict[str, Any]) -> str:
    return json.dumps(message, ensure_ascii=False, allow_nan=False)


def _invalid_constant(value: str) -> Any:
    raise ValueError(f"non-finite JSON number {value!r}")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"json number {value!r} exceeds the finite float range")
    return number
