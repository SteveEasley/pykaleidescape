"""Class handling network connection to hardware device."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import time
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, cast

from . import const
from .error import (
    MessageParseError,
    RequestNotSentError,
    RequestOutcomeUnknownError,
    format_error,
)
from .message import Response

if TYPE_CHECKING:
    from .dispatcher import Dispatcher
    from .message import Request

_LOGGER = logging.getLogger(__name__)

SEPARATOR = "\n"
SEPARATOR_BYTES = SEPARATOR.encode("latin-1")


def _enable_keepalive(sock: socket.socket) -> None:
    """Have the OS drop a connection whose peer went silent for about a minute."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, value in (
        ("TCP_KEEPIDLE", 30),
        ("TCP_KEEPALIVE", 30),
        ("TCP_KEEPINTVL", 10),
        ("TCP_KEEPCNT", 3),
        ("TCP_USER_TIMEOUT", 60_000),
    ):
        if (option := getattr(socket, name, None)) is not None:
            sock.setsockopt(socket.IPPROTO_TCP, option, value)


class Connection:
    """Class handling network connection to hardware device."""

    def __init__(
        self,
        dispatcher: Dispatcher,
        on_event: Callable[[Response], Coroutine[object, object, object]] | None = None,
        on_reconnect: Callable[[], Coroutine[object, object, object]] | None = None,
    ) -> None:
        """Initializes connection."""
        self._dispatcher = dispatcher
        self._on_event: (
            Callable[[Response], Coroutine[object, object, object]] | None
        ) = on_event
        self._on_reconnect: Callable[[], Coroutine[object, object, object]] | None = (
            on_reconnect
        )

        self._ip: str | None = None
        self._port: int | None = None
        self._timeout: float | None = None
        self._state: str = const.STATE_DISCONNECTED
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._response_handler_task: asyncio.Task | None = None
        self._reconnect_delay: float | None = None
        self._connected_at: float = 0.0
        self._reconnect_task: asyncio.Task | None = None
        self._reconnect_enabled: bool = False
        self._pending_requests: dict[int, Request] = {}
        self._next_seq: int = 0
        self._event_tasks: set[asyncio.Task] = set()

    @property
    def dispatcher(self) -> Dispatcher:
        """Return dispatcher instance."""
        return self._dispatcher

    @property
    def ip(self) -> str | None:
        """Return ip of the server connected to."""
        return self._ip

    @property
    def port(self) -> int | None:
        """Return port of the hardware device to connect to."""
        return self._port

    @property
    def timeout(self) -> float | None:
        """Return connection timeout in seconds."""
        return self._timeout

    @property
    def state(self) -> str:
        """Return state of the connection to the hardware device."""
        return self._state

    async def connect(
        self,
        ip: str,
        port: int,
        timeout: float,  # noqa: ASYNC109 - stored as the per-request timeout
        reconnect: bool = False,
        reconnect_delay: float = const.DEFAULT_RECONNECT_DELAY,
    ) -> None:
        """Connect to the hardware device."""
        if self._state == const.STATE_CONNECTED:
            return

        if self._state == const.STATE_RECONNECTING:
            raise ConnectionError("Reconnecting to the device in the background")

        self._ip = ip
        self._port = port
        self._timeout = timeout

        # Disable auto_reconnect until a good connect
        self._reconnect_enabled = False

        await self._connect()

        self._reconnect_enabled = reconnect
        self._reconnect_delay = reconnect_delay

        _LOGGER.info("Connected to %s", self._ip)

    async def _connect(self) -> None:
        """Connect to server."""
        try:
            async with asyncio.timeout(self._timeout):
                self._reader, self._writer = await asyncio.open_connection(
                    self._ip, self._port
                )
                with contextlib.suppress(OSError):
                    _enable_keepalive(self._writer.get_extra_info("socket"))
        except ConnectionError:
            # Don't allow subclasses of ConnectionError to be cast as OSErrors below
            raise
        except (TimeoutError, OSError) as err:
            # Generalize connection errors
            raise ConnectionError(format_error(err)) from err

        self._response_handler_task = asyncio.create_task(self._response_handler())

        self._connected_at = time.monotonic()
        self._state = const.STATE_CONNECTED

    async def _response_handler(self) -> None:
        """Main loop receiving responses and events from hardware device."""
        assert self._reader

        while True:
            try:
                result = await self._reader.readuntil()

                response = Response.factory(result.decode("latin-1").strip())
                _LOGGER.debug("Response received '%s'", response.message)

                if response.is_event:
                    # Events are unsolicited notifications about a change in state.
                    if self._on_event:
                        task = asyncio.create_task(self._deliver_event(response))
                        self._event_tasks.add(task)
                        task.add_done_callback(self._event_tasks.discard)
                else:
                    if response.seq not in self._pending_requests:
                        # Usually a late reply to a request that already timed out.
                        _LOGGER.warning(
                            "Ignoring response with no pending request '%s'", response
                        )
                    else:
                        request = self._pending_requests[response.seq]
                        request.set(response)
            except (asyncio.IncompleteReadError, OSError) as err:
                asyncio.create_task(self._handle_connection_error(err))
                return
            except MessageParseError:
                _LOGGER.exception("Failed to parse response")
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.exception("Unhandled exception in response handler")
                asyncio.create_task(self._handle_connection_error(err))
                return

    async def _deliver_event(self, response: Response) -> None:
        """Run an event callback and report failures."""
        assert self._on_event is not None
        try:
            await self._on_event(response)
        except Exception:  # pylint: disable=broad-except
            # Application callbacks can raise arbitrary exceptions.
            _LOGGER.exception("Event callback failed")

    async def _handle_connection_error(self, err: Exception):
        """Handle connection failures and schedule reconnect."""
        if self._state != const.STATE_CONNECTED:
            return

        assert self._reconnect_delay is not None
        short_lived = time.monotonic() - self._connected_at < self._reconnect_delay

        await self._disconnect()

        if self._reconnect_enabled:
            self._state = const.STATE_RECONNECTING
            self._reconnect_task = asyncio.create_task(self._reconnect(short_lived))
        else:
            self._state = const.STATE_DISCONNECTED

        _LOGGER.error(
            "Disconnected from %s %s('%s')", self._ip, type(err).__name__, err
        )
        self._dispatcher.send(const.STATE_DISCONNECTED)

    async def _reconnect(self, short_lived: bool):
        """Reconnect to server."""
        assert self._reconnect_delay is not None
        try:
            if short_lived:
                await asyncio.sleep(self._reconnect_delay)

            while True:
                try:
                    await self._connect()
                    break
                except ConnectionError as err:
                    _LOGGER.warning("Failed reconnect to %s with '%s'", self._ip, err)
                    await self._disconnect()
                    await asyncio.sleep(self._reconnect_delay)

            writer = self._writer
            # Cleared first so the callback can call disconnect() without cancelling itself.
            self._reconnect_task = None
            while self._on_reconnect and self._writer is writer:
                try:
                    await self._on_reconnect()
                except (RequestNotSentError, RequestOutcomeUnknownError) as err:
                    _LOGGER.warning(
                        "Post-reconnect refresh of %s failed: %s", self._ip, err
                    )
                    await asyncio.sleep(self._reconnect_delay)
                    continue
                except Exception:  # pylint: disable=broad-except
                    _LOGGER.exception("Post-reconnect callback failed for %s", self._ip)
                break

            if self._writer is writer:
                self._dispatcher.send(const.STATE_CONNECTED)
                _LOGGER.info("Reconnected to %s", self._ip)
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Unhandled exception in reconnect")
            raise

    async def disconnect(self):
        """Disconnect from server."""
        if self._state == const.STATE_DISCONNECTED:
            return

        # Cancel pending reconnect task
        if self._reconnect_task:
            self._reconnect_task.cancel()
            with contextlib.suppress(BaseException):
                await self._reconnect_task
            self._reconnect_task = None

        await self._disconnect()
        self._state = const.STATE_DISCONNECTED

        _LOGGER.info("Disconnected from %s", self._ip)
        self._dispatcher.send(const.STATE_DISCONNECTED)

    async def _disconnect(self):
        """Disconnect from server."""
        if self._response_handler_task:
            self._response_handler_task.cancel()
            with contextlib.suppress(BaseException):
                await self._response_handler_task
            self._response_handler_task = None

        if self._writer:
            self._writer.close()
            self._writer = None

        self._reader = None
        for request in self._pending_requests.values():
            request.fail(RequestOutcomeUnknownError("Connection closed before reply"))
        self._pending_requests.clear()

    async def send(self, request: Request) -> Response:
        """Send request to device"""
        if self._state != const.STATE_CONNECTED:
            err = "Not connected to device"
            _LOGGER.error(err)
            raise RequestNotSentError(err)

        wait = 0.01
        assert self._timeout is not None
        retries = self._timeout * (1 / wait)

        while request.seq < 0:
            try:
                # Devices can only handle 10 concurrent requests. Numbers are handed
                # out in rotation so one freed by a timed-out request is reused last;
                # the device's late reply to it would otherwise reach the next request.
                request.seq = next(
                    seq
                    for i in range(10)
                    if (seq := (self._next_seq + i) % 10) not in self._pending_requests
                )
                self._next_seq = (request.seq + 1) % 10
            except StopIteration as e:
                await asyncio.sleep(wait)
                retries = retries - 1
                if retries <= 0:
                    raise RequestNotSentError("No request sequence available") from e
                continue

        if self._state != const.STATE_CONNECTED or self._writer is None:
            raise RequestNotSentError("Not connected to device")

        self._pending_requests[request.seq] = request

        try:
            assert self._writer
            writer = self._writer
            writer.write(str(request).encode("latin-1") + SEPARATOR_BYTES)
            await writer.drain()
            _LOGGER.debug("Request sent '%s'", request)
            response = await asyncio.wait_for(request.wait(), self._timeout)
        except (TimeoutError, OSError, ConnectionError) as err:
            msg = f"Request '{request}' failed with '{format_error(err)}'"
            _LOGGER.warning(msg)
            raise RequestOutcomeUnknownError(msg) from err

        return response

    def clear(self, request: Request):
        """Release the request's sequence number so another request can use it."""
        # The seq may already belong to a newer request after a disconnect cleared
        # the pending list.
        if self._pending_requests.get(request.seq) is request:
            del self._pending_requests[request.seq]

    @staticmethod
    async def resolve(host: str) -> str:
        """Resolve hostname to ip address."""
        try:
            addrinfo = await asyncio.get_running_loop().getaddrinfo(
                host,
                None,
                family=socket.AF_INET,
                type=socket.SOCK_STREAM,
                proto=socket.IPPROTO_TCP,
            )
            if len(addrinfo) < 1:
                raise ConnectionError("Unexpected zero length addresses response")
        except OSError as err:
            raise ConnectionError(f"Failed to resolve host {host}") from err

        return cast(str, addrinfo[0][4][0])
