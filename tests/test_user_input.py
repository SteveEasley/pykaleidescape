"""Coverage for user input commands and events."""

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from kaleidescape import const
from kaleidescape import message as messages
from kaleidescape.device import Device

from .emulator import Emulator


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("type_code", "prompt", "entry"),
    [("00", "", ""), ("01", "Search", "Hi: there"), ("02", "Chapter", "12")],
)
async def test_get_user_input(
    emulator: Emulator, device: Device, type_code: str, prompt: str, entry: str
):
    """Read the prompt type, prompt and current entry from a player reply."""
    emulator.register_mock_command(
        (const.LOCAL_CPDID,),
        "GET_USER_INPUT",
        (const.SUCCESS, "USER_INPUT", [type_code, prompt, entry]),
    )
    await device.connect()

    response = await device.get_user_input()
    assert isinstance(response, messages.UserInput)
    assert (response.field_type, response.field_prompt, response.field_entry) == (
        int(type_code),
        prompt,
        entry,
    )
    (request,) = emulator.requests_named("GET_USER_INPUT")
    assert request.fields == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "command", "fields"),
    [
        (Device.go_movie_collection, "GO_MOVIE_COLLECTION", ["Watch: Soon"]),
        (Device.go_movie_store, "GO_MOVIE_STORE", []),
        (Device.go_screen_saver, "GO_SCREEN_SAVER", []),
        (Device.stop_screen_saver, "STOP_SCREEN_SAVER", []),
        (Device.keyboard_literal, "KEYBOARD_LITERAL", [":"]),
        (Device.keyboard_literal, "KEYBOARD_LITERAL", [" "]),
        (Device.backspace, "BACKSPACE", []),
        (Device.set_user_input_entry, "SET_USER_INPUT_ENTRY", [r"A:/\B"]),
        (Device.set_user_input_entry, "SET_USER_INPUT_ENTRY", [""]),
    ],
)
async def test_device_commands(
    emulator: Emulator,
    device: Device,
    method: Callable[..., Awaitable[None]],
    command: str,
    fields: list[str],
):
    """Check the command name and decoded arguments received by the player."""
    emulator.register_mock_command((const.LOCAL_CPDID,), command, (const.SUCCESS,))
    await device.connect()

    await method(device, *fields)
    (request,) = emulator.requests_named(command)
    assert request.fields == fields


@pytest.mark.asyncio
@pytest.mark.parametrize("character", ["", "ab", "\n", "\x7f", "é"])
async def test_invalid_keyboard_literal(
    emulator: Emulator, device: Device, character: str
):
    """Reject invalid input before transmitting a keyboard command."""
    await device.connect()
    with pytest.raises(ValueError, match="one printable ASCII character"):
        await device.keyboard_literal(character)
    assert not emulator.requests_named("KEYBOARD_LITERAL")


@pytest.mark.asyncio
async def test_user_input_event_is_dispatched(emulator: Emulator, device: Device):
    """Deliver unsolicited input changes with their original string fields."""
    await device.connect()
    received: asyncio.Queue[tuple] = asyncio.Queue()
    device.dispatcher.connect(lambda *args: received.put_nowait(args))

    fields = ["01", "Search", "Hi: there"]
    await emulator.send_event([const.LOCAL_CPDID], const.SUCCESS, "USER_INPUT", fields)
    assert await asyncio.wait_for(received.get(), 1) == (const.USER_INPUT, fields)
