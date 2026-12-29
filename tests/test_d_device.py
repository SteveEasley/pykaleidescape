"""Tests for device module."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from typing import Any
from unittest.mock import patch

import pytest

from kaleidescape import const
from kaleidescape import message as messages
from kaleidescape.connection import Connection
from kaleidescape.const import ERROR_INCOMPATIBLE_VIDEO_CONFIG, LOCAL_CPDID, SUCCESS
from kaleidescape.device import Device
from kaleidescape.dispatcher import Dispatcher

from . import create_signal
from .emulator import Emulator

# pylint: disable=unused-argument

CONTENT_HANDLE = "26-0.0-S_c446c8e2"


def param_id(value: object) -> str | None:
    """Names parametrized methods and classes in test ids."""
    return getattr(value, "__name__", None)


def play_status_fields(status: str) -> list[str]:
    """Return PLAY_STATUS fields with the given play status and defaults elsewhere."""
    return [status, "1", "00", "00000", "00000", "000", "00000", "00000"]


def mock_power_on(emulator: Emulator) -> None:
    """Make the emulator report the device as powered on."""
    emulator.register_mock_command(
        ("01",),
        messages.GetDevicePowerState.name,
        (SUCCESS, messages.DevicePowerState.name, ["1", "1"]),
    )


async def send_play_status(device: Device, emulator: Emulator, status: str) -> None:
    """Send a PLAY_STATUS event and wait for the device to handle it."""
    signal = create_signal(device.dispatcher, messages.PlayStatus.name)
    await emulator.send_event(
        [LOCAL_CPDID], SUCCESS, messages.PlayStatus.name, play_status_fields(status)
    )
    await asyncio.wait_for(signal.wait(), 1)


@pytest.mark.asyncio
async def test_init(emulator: Emulator, device: Device):
    """Test initialization of device."""
    assert isinstance(device.connection, Connection)
    assert isinstance(device.dispatcher, Dispatcher)
    assert device.host == "127.0.0.1"
    assert device.port == emulator.port
    assert device.is_connected is False
    assert device.serial_number == ""


@pytest.mark.asyncio
async def test_connect(device: Device):
    """Test connect loads system and power state, and disconnect disconnects."""
    await device.connect()
    assert device.is_connected
    assert device.system.serial_number == "00000000123A"
    assert device.serial_number == "00000000123A"
    assert device.system.cpdid == ""
    assert device.system.ip_address == "127.0.0.1"
    assert device.system.protocol == 16
    assert device.system.kos_version == "10.4.2-19218"
    assert device.system.type == "Strato S"
    assert device.system.friendly_name == "Theater"
    assert device.system.movie_zones == 1
    assert device.system.music_zones == 1
    assert device.power.state == const.DEVICE_POWER_STATE_STANDBY
    assert device.power.readiness == const.SYSTEM_READINESS_STATE_IDLE
    assert device.is_server_only is False
    assert device.is_movie_player is True

    await device.disconnect()
    assert not device.is_connected


@pytest.mark.asyncio
async def test_disconnect_during_reconnect(emulator: Emulator):
    """Test Device.disconnect() cancels reconnect in STATE_RECONNECTING."""
    device = Device(
        "127.0.0.1", port=emulator.port, reconnect=True, reconnect_delay=0.1
    )
    disconnect_signal = create_signal(device.dispatcher, const.STATE_DISCONNECTED)

    await device.connect()
    assert device.is_connected

    await emulator.wait_for_client_count(1)
    await emulator.stop()
    await disconnect_signal.wait()
    assert device.connection.state == const.STATE_RECONNECTING

    await device.disconnect()
    assert device.connection.state == const.STATE_DISCONNECTED
    assert not device.is_connected


@pytest.mark.asyncio
async def test_connect_sends_syslog_identification(emulator: Emulator, device: Device):
    """Test connect sends the version from __version__ to syslog.

    importlib.metadata fails in PyInstaller bundles, so the version must come from
    the module attribute. Patching it to a sentinel proves the syslog message uses it.
    """
    sentinel = "0.0.0-test-sentinel"
    with patch("kaleidescape.device.__version__", sentinel):
        await device.connect()

    syslog_requests = emulator.requests_named(messages.SendToSyslog.name)
    assert len(syslog_requests) == 1
    assert syslog_requests[0].fields == [
        "INFORMATION",
        f"pykaleidescape version {sentinel}",
    ]


@pytest.mark.asyncio
async def test_connect_while_playing_loads_playback_state(
    emulator: Emulator, device: Device
):
    """Test connecting to a device that is already playing loads playback state."""
    mock_power_on(emulator)
    emulator.register_mock_command(
        ("01",),
        messages.GetHighlightedSelection.name,
        (SUCCESS, messages.HighlightedSelection.name, [CONTENT_HANDLE]),
    )
    emulator.register_mock_command(
        ("01",),
        messages.GetPlayStatus.name,
        (SUCCESS, messages.PlayStatus.name, play_status_fields("2")),
    )

    await device.connect()

    assert len(emulator.requests_named(messages.GetUiState.name)) == 1
    assert device.power.state == const.DEVICE_POWER_STATE_ON
    assert device.osd.ui_screen == const.UI_STATE_SCREEN_MOVIE_LIST
    assert device.automation.movie_location == const.MOVIE_LOCATION_CONTENT
    assert device.movie.play_status == const.PLAY_STATUS_PLAYING
    assert device.movie.title == "Turtle Odyssey"


@pytest.mark.asyncio
async def test_connect_loads_video_state(emulator: Emulator, device: Device) -> None:
    """Load the current video output without waiting for a change event."""
    mock_power_on(emulator)
    emulator.register_mock_command(
        ("01",),
        messages.GetVideoMode.name,
        (SUCCESS, messages.VideoMode.name, ["00", "00", "17"]),
    )
    emulator.register_mock_command(
        ("01",),
        messages.GetVideoColor.name,
        (SUCCESS, messages.VideoColor.name, ["05", "04", "30", "02"]),
    )

    await device.connect()

    assert device.automation.video_mode == "1080p23976_16:9"
    assert device.automation.video_color_eotf == "dolby_vision"
    assert device.automation.video_color_space == const.VIDEO_COLOR_SPACE_BT2020
    assert device.automation.video_color_depth == const.VIDEO_COLOR_DEPTH_30BIT
    assert device.automation.video_color_sampling == const.VIDEO_COLOR_SAMPLING_YCBCR422


@pytest.mark.asyncio
async def test_get_available_devices(device: Device):
    """Test get available devices."""
    await device.connect()
    fields = await device.get_available_devices()
    assert fields == [LOCAL_CPDID]


@pytest.mark.asyncio
async def test_get_available_serial_numbers(device: Device):
    """Test get available serial numbers."""
    await device.connect()
    fields = await device.get_available_serial_numbers()
    assert fields == ["00000000123A"]


@pytest.mark.asyncio
async def test_refresh_in_standby(emulator: Emulator, device: Device):
    """Test refresh connects but skips playback queries while in standby."""
    await device.refresh()
    assert device.is_connected
    assert device.power.state == const.DEVICE_POWER_STATE_STANDBY
    assert not emulator.requests_named(messages.GetUiState.name)
    assert not emulator.requests_named(messages.GetVideoMode.name)
    assert not emulator.requests_named(messages.GetVideoColor.name)
    assert (
        device.automation.screen_mask_conservative_ratio
        == const.SCREEN_MASK_ASPECT_RATIO_NONE
    )


@pytest.mark.asyncio
async def test_refresh_before_connect_queries_once(emulator: Emulator, device: Device):
    """Test refresh on an unconnected device connects and queries playback once."""
    mock_power_on(emulator)

    await device.refresh()

    assert device.is_connected
    assert len(emulator.requests_named(messages.GetUiState.name)) == 1


@pytest.mark.asyncio
async def test_power_on_event_refreshes_state(emulator: Emulator, device: Device):
    """Test a power-on event updates power state and refreshes playback state."""
    await device.refresh()

    assert device.power.state == const.DEVICE_POWER_STATE_STANDBY
    assert device.osd.ui_screen == const.UI_STATE_SCREEN_UNKNOWN
    assert device.automation.movie_location == const.MOVIE_LOCATION_NONE

    signal = create_signal(device.dispatcher, messages.DevicePowerState.name)
    await emulator.send_event(
        [LOCAL_CPDID], SUCCESS, messages.DevicePowerState.name, ["1"]
    )
    await asyncio.wait_for(signal.wait(), 1)

    assert device.power.state == const.DEVICE_POWER_STATE_ON
    assert device.osd.ui_screen == const.UI_STATE_SCREEN_MOVIE_LIST
    assert device.automation.movie_location == const.MOVIE_LOCATION_CONTENT


@pytest.mark.asyncio
async def test_events(emulator: Emulator, device: Device):
    """Test an event updates device state and is dispatched to listeners."""
    await device.connect()
    assert device.power.readiness == const.SYSTEM_READINESS_STATE_IDLE

    signal = create_signal(device.dispatcher, messages.SystemReadinessState.name)
    await emulator.send_event(
        [LOCAL_CPDID], SUCCESS, messages.SystemReadinessState.name, ["0"]
    )
    await asyncio.wait_for(signal.wait(), 1)
    assert device.power.readiness == const.SYSTEM_READINESS_STATE_READY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "request_type"),
    [
        (Device.leave_standby, messages.LeaveStandby),
        (Device.enter_standby, messages.EnterStandby),
        (Device.play, messages.Play),
        (Device.pause, messages.Pause),
        (Device.stop, messages.Stop),
        (Device.next, messages.Next),
        (Device.previous, messages.Previous),
        (Device.replay, messages.Replay),
        (Device.scan_forward, messages.ScanForward),
        (Device.scan_reverse, messages.ScanReverse),
        (Device.select, messages.Select),
        (Device.up, messages.Up),
        (Device.down, messages.Down),
        (Device.left, messages.Left),
        (Device.right, messages.Right),
        (Device.cancel, messages.Cancel),
        (Device.status_and_settings, messages.StatusAndSettings),
        (Device.intermission_toggle, messages.IntermissionToggle),
        (Device.go_movie_list, messages.GoMovieList),
        (Device.go_movie_collections, messages.GoMovieCollections),
        (Device.go_movies, messages.GoMovies),
        (Device.go_movie_covers, messages.GoMovieCovers),
        (Device.menu_toggle, messages.MenuToggle),
        (Device.play_or_pause, messages.PlayOrPause),
        (Device.pause_on, messages.PauseOn),
        (Device.pause_off, messages.PauseOff),
        (Device.page_up, messages.PageUp),
        (Device.page_down, messages.PageDown),
        (Device.details, messages.Details),
        (Device.go_search, messages.GoSearch),
        (Device.menu_on, messages.MenuOn),
        (Device.menu_off, messages.MenuOff),
        (Device.back, messages.Cancel),
    ],
    ids=param_id,
)
async def test_commands(
    emulator: Emulator,
    device: Device,
    method: Callable[[Device], Awaitable[None]],
    request_type: type[messages.Request],
):
    """Test each command method sends its protocol command."""
    await device.connect()

    await method(device)

    sent = emulator.requests_named(request_type.name)
    assert len(sent) == 1
    assert sent[0].fields == []


@pytest.mark.asyncio
async def test_get_content_details(device: Device):
    """Test command involving multiline response."""
    await device.refresh()
    res = await device.get_content_details(CONTENT_HANDLE)
    assert res.field_handle == CONTENT_HANDLE
    assert res.field_table == "movies"
    assert res.field_title == "Turtle Odyssey"


@pytest.mark.asyncio
async def test_play_status_with_empty_highlighted(emulator: Emulator, device: Device):
    """Test playback starting with no highlighted title skips content details."""
    mock_power_on(emulator)
    await device.refresh()
    assert device.power.state == const.DEVICE_POWER_STATE_ON
    assert device.osd.highlighted == ""

    await send_play_status(device, emulator, "2")

    assert device.movie.play_status == const.PLAY_STATUS_PLAYING
    assert not emulator.requests_named(messages.GetContentDetails.name)


@pytest.mark.asyncio
async def test_play_status_updates_content_details(emulator: Emulator, device: Device):
    """Test playback starting loads the title, and stopping clears it."""
    mock_power_on(emulator)
    emulator.register_mock_command(
        ("01",),
        messages.GetHighlightedSelection.name,
        (SUCCESS, messages.HighlightedSelection.name, [CONTENT_HANDLE]),
    )
    await device.refresh()
    assert device.osd.highlighted == CONTENT_HANDLE
    assert device.movie.title == ""

    await send_play_status(device, emulator, "2")
    assert device.movie.play_status == const.PLAY_STATUS_PLAYING
    assert device.movie.handle == CONTENT_HANDLE
    assert device.movie.title == "Turtle Odyssey"

    await send_play_status(device, emulator, "0")
    assert device.movie.play_status == const.PLAY_STATUS_NONE
    assert device.movie.handle == ""
    assert device.movie.title == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "value", "event"),
    [
        (Device.set_volume_capabilities, 0, "VOLUME_CAPABILITIES=0"),
        (Device.set_volume_capabilities, 31, "VOLUME_CAPABILITIES=31"),
        (Device.set_volume_level, 0, "VOLUME_LEVEL=0"),
        (Device.set_volume_level, 100, "VOLUME_LEVEL=100"),
        (Device.set_volume_muted, True, const.USER_DEFINED_EVENT_MUTE_ON_FB),
        (Device.set_volume_muted, False, const.USER_DEFINED_EVENT_MUTE_OFF_FB),
    ],
    ids=param_id,
)
async def test_volume_events(
    emulator: Emulator,
    device: Device,
    method: Callable[[Device, Any], Awaitable[None]],
    value: int | bool,
    event: str,
):
    """Test volume methods send the matching user defined event."""
    await device.connect()

    await method(device, value)

    sent = emulator.requests_named(messages.SendEvent.name)
    assert len(sent) == 1
    assert sent[0].fields == [event]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "value", "error"),
    [
        (Device.set_volume_capabilities, "15", TypeError),
        (Device.set_volume_capabilities, True, TypeError),
        (Device.set_volume_capabilities, -1, ValueError),
        (Device.set_volume_capabilities, 32, ValueError),
        (Device.set_volume_level, "50", TypeError),
        (Device.set_volume_level, True, TypeError),
        (Device.set_volume_level, -1, ValueError),
        (Device.set_volume_level, 101, ValueError),
        (Device.set_volume_muted, "true", TypeError),
        (Device.set_volume_muted, 1, TypeError),
    ],
    ids=param_id,
)
async def test_volume_events_invalid(
    emulator: Emulator,
    device: Device,
    method: Callable[[Device, Any], Awaitable[None]],
    value: object,
    error: type[Exception],
):
    """Test volume methods reject invalid values without sending anything."""
    await device.connect()

    with pytest.raises(error):
        await method(device, value)
    assert not emulator.requests_named(messages.SendEvent.name)


@pytest.mark.asyncio
async def test_refresh_after_reconnect(emulator: Emulator):
    """Test device state is refreshed after auto-reconnect."""
    device = Device(
        "127.0.0.1", port=emulator.port, reconnect=True, reconnect_delay=0.1
    )
    connect_signal = create_signal(device.dispatcher, const.STATE_CONNECTED)
    disconnect_signal = create_signal(device.dispatcher, const.STATE_DISCONNECTED)

    await device.connect()
    assert device.power.state == const.DEVICE_POWER_STATE_STANDBY

    mock_power_on(emulator)
    # Older players can report an HDMI mode but refuse GET_VIDEO_COLOR.
    emulator.register_mock_command(
        ("01",), messages.GetVideoColor.name, (const.ERROR_INVALID_REQUEST,)
    )
    emulator.register_mock_command(
        ("01",),
        messages.GetVideoMode.name,
        (SUCCESS, messages.VideoMode.name, ["00", "00", "18"]),
    )

    await emulator.wait_for_client_count(1)
    await emulator.stop()
    await disconnect_signal.wait()

    # on_reconnect runs to completion before STATE_CONNECTED is dispatched.
    await emulator.start()
    await connect_signal.wait()
    assert device.is_connected
    assert device.power.state == const.DEVICE_POWER_STATE_ON
    assert device.osd.ui_screen == const.UI_STATE_SCREEN_MOVIE_LIST
    assert emulator.requests_named(messages.GetVideoColor.name)
    assert device.automation.video_color_eotf == const.VIDEO_COLOR_EOTF_UNKNOWN
    assert device.automation.video_mode == const.VIDEO_MODE_1080P24_16X9

    await device.disconnect()


@pytest.mark.asyncio
async def test_drop_after_on_reconnect_queries(emulator: Emulator):
    """Test a drop right after the post-reconnect queries leaves one connection.

    The refresh finishing on_reconnect must not open a connection beside the
    reconnect that the drop starts.
    """
    mock_power_on(emulator)
    device = Device(
        "127.0.0.1",
        port=emulator.port,
        timeout=0.5,
        reconnect=True,
        reconnect_delay=0.1,
    )
    sent: list[bool] = []
    device.dispatcher.connect(
        lambda event, *args: (
            sent.append(device.is_connected) if event == const.STATE_CONNECTED else None
        )
    )
    recovered = create_signal(device.dispatcher, const.STATE_CONNECTED)

    await device.connect()
    await emulator.wait_for_client_count(1)
    emulator.close_after_requests(2)
    await emulator.drop_clients()
    await asyncio.wait_for(recovered.wait(), 5)

    try:
        await asyncio.wait_for(emulator.wait_for_client_count(1), 5)
        assert sent == [True]
        assert emulator.accepted == 3
    finally:
        await device.disconnect()


@pytest.mark.asyncio
async def test_disconnect_during_on_reconnect(emulator: Emulator):
    """Test disconnect() while on_reconnect runs is not undone by its refresh."""
    device = Device(
        "127.0.0.1", port=emulator.port, reconnect=True, reconnect_delay=0.1
    )
    done = asyncio.Event()
    original = device.connection._on_reconnect  # pylint: disable=protected-access
    assert original is not None
    get_readiness = device._get_system_readiness_state  # pylint: disable=protected-access

    async def disconnect_after_queries():
        result = await get_readiness()
        await device.disconnect()
        return result

    async def on_reconnect():
        try:
            await original()
        finally:
            done.set()

    await device.connect()
    await emulator.wait_for_client_count(1)
    with (
        patch.object(device.connection, "_on_reconnect", on_reconnect),
        patch.object(device, "_get_system_readiness_state", disconnect_after_queries),
    ):
        await emulator.drop_clients()
        await asyncio.wait_for(done.wait(), 5)

    assert device.connection.state == const.STATE_DISCONNECTED
    await asyncio.wait_for(emulator.wait_for_client_count(0), 5)
    assert emulator.accepted == 2


@pytest.mark.asyncio
async def test_connect_and_refresh_while_reconnecting(emulator: Emulator):
    """Test connect() and refresh() raise while reconnecting."""
    device = Device(
        "127.0.0.1", port=emulator.port, reconnect=True, reconnect_delay=0.1
    )
    disconnect_signal = create_signal(device.dispatcher, const.STATE_DISCONNECTED)

    await device.connect()
    await emulator.wait_for_client_count(1)
    await emulator.stop()
    await disconnect_signal.wait()
    assert device.connection.state == const.STATE_RECONNECTING

    with pytest.raises(ConnectionError, match="Reconnecting"):
        await device.connect()
    with pytest.raises(ConnectionError, match="Reconnecting"):
        await device.refresh()
    assert device.connection.state == const.STATE_RECONNECTING

    await device.disconnect()


@pytest.mark.asyncio
async def test_connect_does_not_reconnect(emulator: Emulator, device: Device):
    """Test the refresh ending connect() does not undo a disconnect."""
    send_syslog = device._send_syslog_identification  # pylint: disable=protected-access

    async def disconnect_after_syslog():
        await send_syslog()
        await device.disconnect()

    with patch.object(device, "_send_syslog_identification", disconnect_after_syslog):
        await device.connect()

    assert not device.is_connected
    await asyncio.wait_for(emulator.wait_for_client_count(0), 5)
    assert emulator.accepted == 1


@pytest.mark.asyncio
async def test_power_event_does_not_connect(emulator: Emulator, device: Device):
    """Test handling an event never opens a connection."""
    event = messages.Response.factory(
        f"{LOCAL_CPDID}/!/000:{messages.DevicePowerState.name}:1:/1"
    )

    await device._handle_event(event)  # pylint: disable=protected-access

    assert device.power.state == const.DEVICE_POWER_STATE_ON
    assert not device.is_connected
    assert emulator.accepted == 0


@pytest.mark.asyncio
async def test_refresh_partial_failure(emulator: Emulator, device: Device):
    """Test refresh applies the queries that succeed when another one fails.

    Devices without masking calibration or CinemaScope return error 028
    (Incompatible video configuration) for GET_SCREEN_MASK2.
    """
    emulator.register_mock_command(
        ("01",),
        messages.GetScreenMask2.name,
        (ERROR_INCOMPATIBLE_VIDEO_CONFIG,),
    )
    emulator.register_mock_command(
        ("01",),
        messages.GetPlayStatus.name,
        (SUCCESS, messages.PlayStatus.name, play_status_fields("1")),
    )
    emulator.register_mock_command(
        ("01",),
        messages.GetScreenMask.name,
        (SUCCESS, messages.ScreenMask.name, ["01", "000", "000", "05", "0000", "0000"]),
    )
    emulator.register_mock_command(
        ("01",),
        messages.GetCinemascapeMode.name,
        (SUCCESS, messages.CinemascapeMode.name, ["1"]),
    )
    emulator.register_mock_command(
        ("01",),
        messages.GetCinemascapeMask.name,
        (SUCCESS, messages.CinemascapeMask.name, ["175"]),
    )
    mock_power_on(emulator)

    await device.connect()
    assert device.power.state == const.DEVICE_POWER_STATE_ON

    await device.refresh()

    assert emulator.requests_named(messages.GetScreenMask2.name)
    assert device.osd.ui_screen == const.UI_STATE_SCREEN_MOVIE_LIST
    assert device.movie.play_status == const.PLAY_STATUS_PAUSED
    assert device.automation.movie_location == const.MOVIE_LOCATION_CONTENT
    assert device.automation.screen_mask_ratio == const.SCREEN_MASK_ASPECT_RATIO_133
    assert device.automation.cinemascape_mode == const.CINEMASCAPE_MODE_ANAMORPHIC
    # Fetched only after the gathered queries, so refresh carried on past the error.
    assert device.automation.cinemascape_mask == 175


def reconnecting_device(emulator: Emulator) -> tuple[Device, list[tuple[str, str]]]:
    """Return a device that reconnects and a log of its state at each STATE_CONNECTED."""
    device = Device(
        "127.0.0.1",
        port=emulator.port,
        timeout=0.2,
        reconnect=True,
        reconnect_delay=0.05,
    )
    sent: list[tuple[str, str]] = []
    device.dispatcher.connect(
        lambda event, *args: (
            sent.append((device.power.state, device.movie.play_status))
            if event == const.STATE_CONNECTED
            else None
        )
    )
    return device, sent


def answer_after_first_attempt(
    emulator: Emulator, device: Device, getter: str, name: str, answer: tuple
) -> AbstractContextManager[Any]:
    """Make the emulator answer request name once the device's getter ran, unanswered."""
    original = getattr(device, getter)

    async def get_then_answer():
        try:
            return await original()
        finally:
            emulator.register_mock_command(("01",), name, answer)

    return patch.object(device, getter, get_then_answer)


@pytest.mark.asyncio
async def test_reconnect_retries_unanswered_power_query(emulator: Emulator):
    """Test a reconnect whose first queries go unanswered is retried until current.

    STATE_CONNECTED is sent once, after the player answered, on the same connection.
    """
    mock_power_on(emulator)
    device, sent = reconnecting_device(emulator)
    recovered = create_signal(device.dispatcher, const.STATE_CONNECTED)
    await device.connect()
    await emulator.wait_for_client_count(1)

    emulator.register_mock_command(("01",), messages.GetDevicePowerState.name, [])
    try:
        with answer_after_first_attempt(
            emulator,
            device,
            "_get_device_power_state",
            messages.GetDevicePowerState.name,
            (SUCCESS, messages.DevicePowerState.name, ["0", "0"]),
        ):
            await emulator.drop_clients()
            await asyncio.wait_for(recovered.wait(), 5)

        assert sent == [(const.DEVICE_POWER_STATE_STANDBY, const.PLAY_STATUS_NONE)]
        assert emulator.accepted == 2
    finally:
        await device.disconnect()


@pytest.mark.asyncio
async def test_reconnect_retries_unanswered_query_despite_refusal(emulator: Emulator):
    """Test one unanswered gathered query is retried although a later one is refused.

    The cinemascape mask query is refused (028) and only sent after the gathered
    ones, so it must not hide the missing answer.
    """
    mock_power_on(emulator)
    emulator.register_mock_command(
        ("01",),
        messages.GetCinemascapeMode.name,
        (SUCCESS, messages.CinemascapeMode.name, ["1"]),
    )
    emulator.register_mock_command(
        ("01",),
        messages.GetCinemascapeMask.name,
        (SUCCESS, messages.CinemascapeMask.name, ["175"]),
    )
    device, sent = reconnecting_device(emulator)
    recovered = create_signal(device.dispatcher, const.STATE_CONNECTED)
    await device.connect()
    await emulator.wait_for_client_count(1)

    emulator.register_mock_command(("01",), messages.GetPlayStatus.name, [])
    emulator.register_mock_command(
        ("01",), messages.GetCinemascapeMask.name, (ERROR_INCOMPATIBLE_VIDEO_CONFIG,)
    )
    try:
        with answer_after_first_attempt(
            emulator,
            device,
            "_get_play_status",
            messages.GetPlayStatus.name,
            (SUCCESS, messages.PlayStatus.name, play_status_fields("2")),
        ):
            await emulator.drop_clients()
            await asyncio.wait_for(recovered.wait(), 5)

        assert sent == [(const.DEVICE_POWER_STATE_ON, const.PLAY_STATUS_PLAYING)]
        assert emulator.accepted == 2
    finally:
        await device.disconnect()


@pytest.mark.asyncio
async def test_reconnect_does_not_retry_refused_query(emulator: Emulator):
    """Test a refused query after a reconnect is an answer: no retry, then connected.

    The refresh also carries on past it, to the cinemascape mask query.
    """
    mock_power_on(emulator)
    emulator.register_mock_command(
        ("01",), messages.GetScreenMask2.name, (ERROR_INCOMPATIBLE_VIDEO_CONFIG,)
    )
    emulator.register_mock_command(
        ("01",),
        messages.GetCinemascapeMode.name,
        (SUCCESS, messages.CinemascapeMode.name, ["1"]),
    )
    emulator.register_mock_command(
        ("01",),
        messages.GetCinemascapeMask.name,
        (SUCCESS, messages.CinemascapeMask.name, ["175"]),
    )
    device, sent = reconnecting_device(emulator)
    recovered = create_signal(device.dispatcher, const.STATE_CONNECTED)
    await device.connect()
    await emulator.wait_for_client_count(1)

    await emulator.drop_clients()
    try:
        await asyncio.wait_for(recovered.wait(), 5)
        await asyncio.sleep(0.25)

        assert sent == [(const.DEVICE_POWER_STATE_ON, const.PLAY_STATUS_NONE)]
        assert len(emulator.requests_named(messages.GetScreenMask2.name)) == 2
        assert len(emulator.requests_named(messages.GetCinemascapeMask.name)) == 2
        assert emulator.accepted == 2
    finally:
        await device.disconnect()


@pytest.mark.asyncio
async def test_reconnect_clears_details_of_stopped_movie(emulator: Emulator):
    """Test a movie that stopped during a drop is gone after the reconnect."""
    mock_power_on(emulator)
    emulator.register_mock_command(
        ("01",),
        messages.GetHighlightedSelection.name,
        (SUCCESS, messages.HighlightedSelection.name, [CONTENT_HANDLE]),
    )
    emulator.register_mock_command(
        ("01",),
        messages.GetPlayStatus.name,
        (SUCCESS, messages.PlayStatus.name, play_status_fields("2")),
    )
    device, sent = reconnecting_device(emulator)
    recovered = create_signal(device.dispatcher, const.STATE_CONNECTED)
    await device.connect()
    await emulator.wait_for_client_count(1)
    assert device.movie.title == "Turtle Odyssey"

    emulator.register_mock_command(
        ("01",),
        messages.GetPlayStatus.name,
        (SUCCESS, messages.PlayStatus.name, play_status_fields("0")),
    )
    await emulator.drop_clients()
    try:
        await asyncio.wait_for(recovered.wait(), 5)

        assert sent == [(const.DEVICE_POWER_STATE_ON, const.PLAY_STATUS_NONE)]
        assert device.movie.handle == ""
        assert device.movie.title == ""
    finally:
        await device.disconnect()
