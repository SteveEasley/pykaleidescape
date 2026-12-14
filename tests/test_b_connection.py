"""Tests for connection module."""

import asyncio
import errno
import socket
from unittest.mock import patch

import pytest

from kaleidescape.connection import Connection
from kaleidescape.const import (
    ERROR_INCOMPATIBLE_VIDEO_CONFIG,
    STATE_CONNECTED,
    STATE_DISCONNECTED,
    STATE_RECONNECTING,
)
from kaleidescape.dispatcher import Dispatcher
from kaleidescape.error import (
    MessageError,
    RequestNotSentError,
    RequestOutcomeUnknownError,
)
from kaleidescape.message import Response

from . import create_signal
from .emulator import Emulator

# pylint: disable=unused-argument

# Never reached: the tests using it replace asyncio.open_connection.
UNUSED_PORT = 10000


@pytest.mark.asyncio
async def test_init():
    """Test a new connection is disconnected and disconnecting it is a no-op."""
    dispatcher = Dispatcher()
    events: list[str] = []
    dispatcher.connect(lambda event, *args: events.append(event))
    connection = Connection(dispatcher)
    assert connection.dispatcher is dispatcher
    assert connection.state == STATE_DISCONNECTED

    await connection.disconnect()
    await asyncio.sleep(0)
    assert connection.state == STATE_DISCONNECTED
    assert not events


@pytest.mark.asyncio
@pytest.mark.parametrize("reconnect", [False, True])
async def test_connect_refused(emulator: Emulator, reconnect: bool):
    """Test the initial connect raises when refused, even with reconnect enabled."""
    await emulator.stop()
    connection = Connection(Dispatcher())
    with pytest.raises(ConnectionRefusedError):
        await connection.connect(
            "127.0.0.1", port=emulator.port, timeout=1, reconnect=reconnect
        )
    assert connection.state == STATE_DISCONNECTED


@pytest.mark.asyncio
@pytest.mark.parametrize("reconnect", [False, True])
async def test_connect_timeout(reconnect: bool):
    """Test the initial connect raises ConnectionError when it times out."""

    async def never_connects(*args, **kwargs):
        await asyncio.Event().wait()

    connection = Connection(Dispatcher())
    with (
        patch("asyncio.open_connection", never_connects),
        pytest.raises(ConnectionError) as err,
    ):
        await connection.connect(
            "127.0.0.1", port=UNUSED_PORT, timeout=0.1, reconnect=reconnect
        )
    assert isinstance(err.value.__cause__, TimeoutError)
    assert connection.state == STATE_DISCONNECTED


@pytest.mark.asyncio
async def test_connect_os_error():
    """Test OS errors that are not ConnectionErrors are raised as ConnectionError."""

    async def unreachable(*args, **kwargs):
        raise OSError(errno.EHOSTUNREACH, "No route to host")

    connection = Connection(Dispatcher())
    with (
        patch("asyncio.open_connection", unreachable),
        pytest.raises(ConnectionError) as err,
    ):
        await connection.connect("127.0.0.1", port=UNUSED_PORT, timeout=1)
    assert isinstance(err.value.__cause__, OSError)
    assert "No route to host" in str(err.value)
    assert connection.state == STATE_DISCONNECTED


@pytest.mark.asyncio
async def test_connect_succeeds(emulator: Emulator):
    """Test connect stores its settings and does not dispatch STATE_CONNECTED."""
    dispatcher = Dispatcher()
    events: list[str] = []
    dispatcher.connect(lambda event, *args: events.append(event))
    connection = Connection(dispatcher)

    await connection.connect("127.0.0.1", port=emulator.port, timeout=1)
    await asyncio.sleep(0)
    assert connection.ip == "127.0.0.1"
    assert connection.port == emulator.port
    assert connection.timeout == 1
    assert connection.state == STATE_CONNECTED
    assert not events

    await connection.disconnect()


@pytest.mark.asyncio
async def test_manual_disconnect(connection: Connection):
    """Test disconnect updates state and emits signal."""
    signal = create_signal(connection.dispatcher, STATE_DISCONNECTED)
    await connection.disconnect()
    await signal.wait()
    assert connection.state == STATE_DISCONNECTED


@pytest.mark.asyncio
async def test_server_disconnect(emulator: Emulator, connection: Connection):
    """Test the server dropping the connection disconnects when reconnect is off."""
    assert connection.state == STATE_CONNECTED
    signal = create_signal(connection.dispatcher, STATE_DISCONNECTED)
    await emulator.wait_for_client_count(1)
    await emulator.stop()
    await signal.wait()
    assert connection.state == STATE_DISCONNECTED


@pytest.mark.asyncio
async def test_reconnect(emulator: Emulator):
    """Test a dropped connection reconnects, then calls on_reconnect."""
    dispatcher = Dispatcher()
    on_reconnect_called = asyncio.Event()

    async def on_reconnect():
        on_reconnect_called.set()

    connection = Connection(dispatcher, on_reconnect=on_reconnect)
    connect_signal = create_signal(dispatcher, STATE_CONNECTED)
    disconnect_signal = create_signal(dispatcher, STATE_DISCONNECTED)

    await connection.connect(
        "127.0.0.1", port=emulator.port, timeout=1, reconnect=True, reconnect_delay=0.1
    )
    assert connection.state == STATE_CONNECTED

    await emulator.wait_for_client_count(1)
    await emulator.stop()
    await disconnect_signal.wait()
    assert connection.state == STATE_RECONNECTING
    assert not on_reconnect_called.is_set()

    await emulator.start()
    await connect_signal.wait()
    assert connection.state == STATE_CONNECTED
    assert on_reconnect_called.is_set()

    await connection.disconnect()


@pytest.mark.asyncio
async def test_reconnect_cancelled(emulator: Emulator):
    """Test disconnect cancels a pending reconnect for good."""
    dispatcher = Dispatcher()
    connection = Connection(dispatcher)
    disconnect_signal = create_signal(dispatcher, STATE_DISCONNECTED)

    await connection.connect(
        "127.0.0.1", port=emulator.port, timeout=1, reconnect=True, reconnect_delay=0.1
    )
    await emulator.wait_for_client_count(1)
    await emulator.stop()
    await disconnect_signal.wait()
    assert connection.state == STATE_RECONNECTING

    await connection.disconnect()
    assert connection.state == STATE_DISCONNECTED

    # Leave time for several reconnect attempts had the reconnect not been cancelled.
    await emulator.start()
    await asyncio.sleep(0.3)
    assert connection.state == STATE_DISCONNECTED


@pytest.mark.asyncio
async def test_unhandled_exception_triggers_reconnect(emulator: Emulator):
    """Test that unhandled exceptions in _response_handler trigger reconnect."""
    dispatcher = Dispatcher()
    connection = Connection(dispatcher)
    states: list[str] = []
    connect_signal = create_signal(dispatcher, STATE_CONNECTED)
    disconnect_signal = create_signal(dispatcher, STATE_DISCONNECTED)

    # A sync listener records the state as the signal is dispatched, before the
    # reconnect task can change it.
    def on_disconnect(event, *args):
        if event == STATE_DISCONNECTED:
            states.append(connection.state)

    dispatcher.connect(on_disconnect)

    await connection.connect(
        "127.0.0.1", port=emulator.port, timeout=1, reconnect=True, reconnect_delay=0.1
    )
    await emulator.wait_for_client_count(1)

    with patch.object(Response, "factory", side_effect=RuntimeError("simulated")):
        await emulator.send_event(["01"], 0, "DEVICE_POWER_STATE", ["0"])
        await disconnect_signal.wait()

    assert states == [STATE_RECONNECTING]

    await connect_signal.wait()
    assert connection.state == STATE_CONNECTED

    await connection.disconnect()


async def recover_from_drop_during_on_reconnect(
    emulator: Emulator, fail_when: str
) -> tuple[Connection, list[tuple[str, bool]]]:
    """Drop the connection, then drop its replacement while on_reconnect runs.

    The first on_reconnect fails once fail_when has happened, either "dropped"
    (the second drop is handled, so it fails at once) or "recovered" (the new
    connection finished recovering, so it fails slowly). Returns the connection and
    one (state, on_reconnect finished for this connection) entry per
    STATE_CONNECTED sent.
    """
    dispatcher = Dispatcher()
    calls = 0
    finished: set[int] = set()
    sent: list[tuple[str, bool]] = []
    entered = asyncio.Event()
    gate = asyncio.Event()
    first_done = asyncio.Event()

    async def on_reconnect():
        nonlocal calls
        calls += 1
        call = calls
        try:
            if call == 1:
                entered.set()
                await gate.wait()
                raise TimeoutError("simulated")
        finally:
            finished.add(call)
            if call == 1:
                first_done.set()

    def on_event(event, *args):
        if event == STATE_CONNECTED:
            sent.append((connection.state, calls in finished))
            if fail_when == "recovered":
                gate.set()
        elif (
            event == STATE_DISCONNECTED and entered.is_set() and fail_when == "dropped"
        ):
            gate.set()

    connection = Connection(dispatcher, on_reconnect=on_reconnect)
    dispatcher.connect(on_event)
    recovered = create_signal(dispatcher, STATE_CONNECTED)

    await connection.connect(
        "127.0.0.1", port=emulator.port, timeout=1, reconnect=True, reconnect_delay=0.1
    )
    await emulator.wait_for_client_count(1)
    await emulator.drop_clients()
    await asyncio.wait_for(entered.wait(), 5)
    await emulator.wait_for_client_count(1)
    await emulator.drop_clients()
    await asyncio.wait_for(first_done.wait(), 5)
    await asyncio.wait_for(recovered.wait(), 5)
    await asyncio.wait_for(emulator.wait_for_client_count(1), 5)
    return connection, sent


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_when", ["dropped", "recovered"])
async def test_drop_during_on_reconnect(emulator: Emulator, fail_when: str):
    """Test a connection dropping while on_reconnect runs recovers exactly once.

    The failing on_reconnect belongs to a connection that is already gone, so it
    must neither report it as connected nor start another reconnect.
    """
    connection, sent = await recover_from_drop_during_on_reconnect(emulator, fail_when)
    try:
        assert sent == [(STATE_CONNECTED, True)]
        assert connection.state == STATE_CONNECTED
        assert emulator.accepted == 3
    finally:
        await connection.disconnect()


@pytest.mark.asyncio
async def test_disconnect_after_drop_during_on_reconnect(emulator: Emulator):
    """Test disconnect leaves nothing open or reconnecting after such a recovery."""
    connection, _ = await recover_from_drop_during_on_reconnect(emulator, "dropped")
    await connection.disconnect()
    await asyncio.wait_for(emulator.wait_for_client_count(0), 5)

    await asyncio.sleep(0.25)
    assert connection.state == STATE_DISCONNECTED
    assert emulator.accepted == 3
    await emulator.wait_for_client_count(0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "retried"),
    [
        (RequestNotSentError("simulated"), True),
        (RequestOutcomeUnknownError("simulated"), True),
        (MessageError(ERROR_INCOMPATIBLE_VIDEO_CONFIG), False),
        (ValueError("simulated"), False),
    ],
    ids=["not_sent", "outcome_unknown", "refusal", "other"],
)
async def test_on_reconnect_retried_only_without_answer(
    emulator: Emulator, caplog, error: Exception, retried: bool
):
    """Test only a missing answer repeats on_reconnect on the same connection.

    STATE_CONNECTED is sent once, after the last call, with no extra connection.
    """
    dispatcher = Dispatcher()
    calls = 0
    sent: list[int] = []

    async def on_reconnect():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise error

    dispatcher.connect(
        lambda event, *args: sent.append(calls) if event == STATE_CONNECTED else None
    )
    connection = Connection(dispatcher, on_reconnect=on_reconnect)
    recovered = create_signal(dispatcher, STATE_CONNECTED)
    await connection.connect(
        "127.0.0.1", port=emulator.port, timeout=1, reconnect=True, reconnect_delay=0.1
    )
    await emulator.wait_for_client_count(1)
    await emulator.drop_clients()
    await asyncio.wait_for(recovered.wait(), 5)

    try:
        await asyncio.sleep(0.25)
        assert calls == (2 if retried else 1)
        assert sent == [calls]
        assert emulator.accepted == 2
        assert any(r.exc_info for r in caplog.records) != retried
    finally:
        await connection.disconnect()


async def leave_on_reconnect_waiting_to_retry(
    emulator: Emulator, leave: str
) -> tuple[Connection, list[str], list[int]]:
    """Make the first on_reconnect fail, then "drop" or "disconnect" while it waits.

    Returns the connection, the signals sent and one entry per on_reconnect call
    made, after twice the retry delay.
    """
    dispatcher = Dispatcher()
    events: list[str] = []
    calls: list[int] = []
    entered = asyncio.Event()

    async def on_reconnect():
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            entered.set()
            raise RequestOutcomeUnknownError("simulated")

    dispatcher.connect(lambda event, *args: events.append(event))
    connection = Connection(dispatcher, on_reconnect=on_reconnect)
    await connection.connect(
        "127.0.0.1", port=emulator.port, timeout=1, reconnect=True, reconnect_delay=0.1
    )
    await emulator.wait_for_client_count(1)
    await emulator.drop_clients()
    await asyncio.wait_for(entered.wait(), 5)
    await emulator.wait_for_client_count(1)
    if leave == "drop":
        await emulator.drop_clients()
        await asyncio.wait_for(emulator.wait_for_client_count(1), 5)
    else:
        await connection.disconnect()
    await asyncio.sleep(0.25)
    return connection, events, calls


@pytest.mark.asyncio
async def test_drop_while_waiting_to_retry_on_reconnect(emulator: Emulator):
    """Test a drop while waiting to retry leaves the old connection's retry dead.

    Only the replacement connection runs on_reconnect again, once, and reports it.
    """
    connection, events, calls = await leave_on_reconnect_waiting_to_retry(
        emulator, "drop"
    )
    try:
        assert calls == [1, 2]
        assert events == [STATE_DISCONNECTED, STATE_DISCONNECTED, STATE_CONNECTED]
        assert connection.state == STATE_CONNECTED
        assert emulator.accepted == 3
    finally:
        await connection.disconnect()
    await asyncio.wait_for(emulator.wait_for_client_count(0), 5)


@pytest.mark.asyncio
async def test_disconnect_while_waiting_to_retry_on_reconnect(emulator: Emulator):
    """Test disconnect() while waiting to retry stops for good, leaving nothing open."""
    connection, events, calls = await leave_on_reconnect_waiting_to_retry(
        emulator, "disconnect"
    )

    assert calls == [1]
    assert events == [STATE_DISCONNECTED, STATE_DISCONNECTED]
    assert connection.state == STATE_DISCONNECTED
    assert emulator.accepted == 2
    await asyncio.wait_for(emulator.wait_for_client_count(0), 5)


@pytest.mark.asyncio
async def test_disconnect_before_drop_is_handled(emulator: Emulator):
    """Test a disconnect() that runs before the drop is handled is not undone."""
    connection = Connection(Dispatcher())
    handled = asyncio.Event()
    # pylint: disable-next=protected-access
    original = connection._handle_connection_error

    async def disconnect_first(err: Exception):
        await connection.disconnect()
        await original(err)
        handled.set()

    await connection.connect(
        "127.0.0.1", port=emulator.port, timeout=1, reconnect=True, reconnect_delay=0.1
    )
    await emulator.wait_for_client_count(1)
    with patch.object(connection, "_handle_connection_error", disconnect_first):
        await emulator.drop_clients()
        await asyncio.wait_for(handled.wait(), 5)

    await asyncio.sleep(0.25)
    assert connection.state == STATE_DISCONNECTED
    assert emulator.accepted == 1
    await emulator.wait_for_client_count(0)


@pytest.mark.asyncio
async def test_connect_while_reconnecting(emulator: Emulator):
    """Test connect() raises while reconnecting, leaving the reconnect untouched."""
    dispatcher = Dispatcher()
    connection = Connection(dispatcher)
    disconnect_signal = create_signal(dispatcher, STATE_DISCONNECTED)
    connect_signal = create_signal(dispatcher, STATE_CONNECTED)

    await connection.connect(
        "127.0.0.1", port=emulator.port, timeout=1, reconnect=True, reconnect_delay=0.1
    )
    await emulator.wait_for_client_count(1)
    await emulator.stop()
    await disconnect_signal.wait()
    assert connection.state == STATE_RECONNECTING

    with pytest.raises(ConnectionError, match="Reconnecting"):
        await connection.connect(
            "127.0.0.2", port=UNUSED_PORT, timeout=7, reconnect=False
        )
    assert connection.state == STATE_RECONNECTING
    assert (connection.ip, connection.port, connection.timeout) == (
        "127.0.0.1",
        emulator.port,
        1,
    )

    await emulator.start()
    await asyncio.wait_for(connect_signal.wait(), 5)
    assert connection.state == STATE_CONNECTED

    connect_signal = create_signal(dispatcher, STATE_CONNECTED)
    await emulator.wait_for_client_count(1)
    await emulator.drop_clients()
    await asyncio.wait_for(connect_signal.wait(), 5)
    assert connection.state == STATE_CONNECTED

    await connection.disconnect()


@pytest.mark.asyncio
async def test_reconnect_without_delay(emulator: Emulator):
    """Test a reconnect_delay of 0 still reconnects."""
    connection = Connection(Dispatcher())
    await connection.connect(
        "127.0.0.1", port=emulator.port, timeout=1, reconnect=True, reconnect_delay=0
    )
    await emulator.wait_for_client_count(1)
    connect_signal = create_signal(connection.dispatcher, STATE_CONNECTED)
    await emulator.drop_clients()
    try:
        await asyncio.wait_for(connect_signal.wait(), 5)
        assert connection.state == STATE_CONNECTED
    finally:
        await connection.disconnect()


@pytest.mark.asyncio
async def test_disconnect_while_connect_attempt_fails(emulator: Emulator):
    """Test disconnect() stops a reconnect whose connect attempt fails just then.

    Before Python 3.12, asyncio.wait_for can swallow a cancellation that arrives as
    the awaited call fails, which leaves the reconnect looping. The ticks sweep
    moves the disconnect() across the moment the attempt fails.
    """

    async def refused(*args, **kwargs):
        for _ in range(2):
            await asyncio.sleep(0)
        raise ConnectionRefusedError

    for ticks in range(8):
        connection = Connection(Dispatcher())
        await connection.connect(
            "127.0.0.1",
            port=emulator.port,
            timeout=1,
            reconnect=True,
            reconnect_delay=0.01,
        )
        await emulator.wait_for_client_count(1)
        # Outlast reconnect_delay, or the reconnect waits and the test proves nothing.
        await asyncio.sleep(0.02)
        disconnected = create_signal(connection.dispatcher, STATE_DISCONNECTED)
        with patch("asyncio.open_connection", refused):
            await emulator.drop_clients()
            await asyncio.wait_for(disconnected.wait(), 5)
            for _ in range(ticks):
                await asyncio.sleep(0)
            # disconnect() swallows the timeout's cancellation, so check it expired.
            async with asyncio.timeout(5) as limit:
                await connection.disconnect()
            assert not limit.expired()
        assert connection.state == STATE_DISCONNECTED


def assert_keepalive(sock: socket.socket) -> None:
    """Assert keepalive is on, with the expected timings where the platform has them."""
    assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
    expected = {
        "TCP_KEEPIDLE": 30,
        "TCP_KEEPALIVE": 30,
        "TCP_KEEPINTVL": 10,
        "TCP_KEEPCNT": 3,
        "TCP_USER_TIMEOUT": 60_000,
    }
    for name, value in expected.items():
        if hasattr(socket, name):
            assert sock.getsockopt(socket.IPPROTO_TCP, getattr(socket, name)) == value


@pytest.mark.asyncio
async def test_keepalive_on_every_connection(emulator: Emulator):
    """Test keepalive is enabled on the first connection and on a reconnect."""
    real_open_connection = asyncio.open_connection
    sockets: list[socket.socket] = []

    async def open_connection(*args, **kwargs):
        reader, writer = await real_open_connection(*args, **kwargs)
        sockets.append(writer.get_extra_info("socket"))
        return reader, writer

    connection = Connection(Dispatcher())
    try:
        with patch("asyncio.open_connection", open_connection):
            await connection.connect(
                "127.0.0.1",
                port=emulator.port,
                timeout=1,
                reconnect=True,
                reconnect_delay=0,
            )
            assert len(sockets) == 1
            assert_keepalive(sockets[0])

            await emulator.wait_for_client_count(1)
            connected = create_signal(connection.dispatcher, STATE_CONNECTED)
            await emulator.drop_clients()
            await asyncio.wait_for(connected.wait(), 5)
            assert len(sockets) == 2
            assert_keepalive(sockets[1])
    finally:
        await connection.disconnect()


@pytest.mark.asyncio
async def test_connect_succeeds_when_keepalive_fails(emulator: Emulator):
    """Test a socket that refuses keepalive options does not fail the connect."""
    connection = Connection(Dispatcher())
    try:
        with patch(
            "kaleidescape.connection._enable_keepalive",
            side_effect=OSError(errno.EINVAL),
        ):
            await connection.connect("127.0.0.1", port=emulator.port, timeout=1)
        assert connection.state == STATE_CONNECTED
    finally:
        await connection.disconnect()


class FakeClock:
    """Stands in for the time module in the connection module."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        """Return the current fake time."""
        return self.now


async def connect_with_long_delay(
    emulator: Emulator,
) -> tuple[Connection, FakeClock]:
    """Connect with a reconnect_delay that no test is willing to sit out."""
    clock = FakeClock()
    connection = Connection(Dispatcher())
    with patch("kaleidescape.connection.time", clock):
        await connection.connect(
            "127.0.0.1",
            port=emulator.port,
            timeout=1,
            reconnect=True,
            reconnect_delay=60,
        )
    await emulator.wait_for_client_count(1)
    return connection, clock


@pytest.mark.asyncio
async def test_short_lived_connection_waits_before_reconnect(emulator: Emulator):
    """Test a connection dropped sooner than reconnect_delay is not retried at once."""
    connection, clock = await connect_with_long_delay(emulator)
    disconnected = create_signal(connection.dispatcher, STATE_DISCONNECTED)
    with patch("kaleidescape.connection.time", clock):
        await emulator.drop_clients()
        await asyncio.wait_for(disconnected.wait(), 5)

    await asyncio.sleep(0.2)
    assert connection.state == STATE_RECONNECTING
    assert emulator.accepted == 1

    async with asyncio.timeout(5) as limit:
        await connection.disconnect()
    assert not limit.expired()
    assert connection.state == STATE_DISCONNECTED
    await asyncio.sleep(0.2)
    assert emulator.accepted == 1
    await emulator.wait_for_client_count(0)


@pytest.mark.asyncio
async def test_long_lived_connection_reconnects_at_once(emulator: Emulator):
    """Test a connection that lasted at least reconnect_delay is retried without a wait."""
    connection, clock = await connect_with_long_delay(emulator)
    connected = create_signal(connection.dispatcher, STATE_CONNECTED)
    clock.now += 61
    with patch("kaleidescape.connection.time", clock):
        await emulator.drop_clients()
        try:
            await asyncio.wait_for(connected.wait(), 5)
            assert connection.state == STATE_CONNECTED
        finally:
            await connection.disconnect()


@pytest.mark.asyncio
async def test_reconnected_connection_lifetime_counts(emulator: Emulator):
    """Test the wait also follows a short-lived connection made by a reconnect."""
    connection, clock = await connect_with_long_delay(emulator)
    connected = create_signal(connection.dispatcher, STATE_CONNECTED)
    clock.now += 61
    with patch("kaleidescape.connection.time", clock):
        await emulator.drop_clients()
        await asyncio.wait_for(connected.wait(), 5)
        await emulator.wait_for_client_count(1)
        assert emulator.accepted == 2

        disconnected = create_signal(connection.dispatcher, STATE_DISCONNECTED)
        await emulator.drop_clients()
        await asyncio.wait_for(disconnected.wait(), 5)
        await asyncio.sleep(0.2)
        assert connection.state == STATE_RECONNECTING
        assert emulator.accepted == 2

        async with asyncio.timeout(5):
            await connection.disconnect()


@pytest.mark.asyncio
async def test_device_that_always_drops_is_retried_once_per_delay():
    """Test a device that accepts and drops every connection is not hammered."""
    accepted = 0

    async def accept_and_close(
        _reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal accepted
        accepted += 1
        writer.close()

    server = await asyncio.start_server(accept_and_close, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    connection = Connection(Dispatcher())
    try:
        await connection.connect(
            "127.0.0.1", port=port, timeout=1, reconnect=True, reconnect_delay=0.2
        )
        await asyncio.sleep(1)
        assert 2 <= accepted <= 10
    finally:
        await connection.disconnect()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_failed_attempts_are_retried_once_per_delay(emulator: Emulator):
    """Test refused attempts are retried one delay apart until the device is back."""
    delay = 0.1
    refused_count = 4
    times: list[float] = []
    enough = asyncio.Event()
    loop = asyncio.get_running_loop()

    async def refused(*args, **kwargs):
        await asyncio.sleep(0)
        times.append(loop.time())
        if len(times) >= refused_count:
            enough.set()
        raise ConnectionRefusedError

    connection = Connection(Dispatcher())
    await connection.connect(
        "127.0.0.1",
        port=emulator.port,
        timeout=1,
        reconnect=True,
        reconnect_delay=delay,
    )
    await emulator.wait_for_client_count(1)
    connected = create_signal(connection.dispatcher, STATE_CONNECTED)
    try:
        with patch("asyncio.open_connection", refused):
            await emulator.drop_clients()
            await asyncio.wait_for(enough.wait(), 30)

        await asyncio.wait_for(connected.wait(), 30)
        assert connection.state == STATE_CONNECTED
        assert times[refused_count - 1] - times[0] >= (refused_count - 1) * delay - 0.02
    finally:
        await connection.disconnect()


@pytest.mark.asyncio
async def test_event_callback_error_is_logged(caplog):
    """Event callback errors are logged with their traceback."""

    async def failing_callback(response):
        raise ValueError("event callback detail")

    connection = Connection(Dispatcher(), on_event=failing_callback)
    response = Response.factory("01/!/000:TEST:/1")
    await connection._deliver_event(response)  # pylint: disable=protected-access
    assert any(
        record.getMessage() == "Event callback failed"
        and record.exc_info
        and str(record.exc_info[1]) == "event callback detail"
        for record in caplog.records
    )
