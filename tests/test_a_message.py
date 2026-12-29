"""Tests for message module."""

import pytest

from kaleidescape import const
from kaleidescape import message as messages
from kaleidescape.error import MessageParseError
from kaleidescape.message import (
    MESSAGE_TYPE_REQUEST,
    MessageParser,
    Request,
    Response,
    UserDefinedEvent,
)


def test_message_parser():
    """Test message parser."""
    parsed = MessageParser("01/2/003:MESSAGE_NAME:/123")
    assert parsed.device_id == "01"
    assert parsed.zone == 0
    assert parsed.seq == 2
    assert parsed.status == 3
    assert parsed.name == "MESSAGE_NAME"
    assert len(parsed.fields) == 0
    assert parsed.checksum == 123


def test_message_parser_with_fields():
    """Test message parser with fields."""
    parsed = MessageParser("01/2/003:MESSAGE_NAME:field1:field2:/123")
    assert parsed.device_id == "01"
    assert parsed.zone == 0
    assert parsed.seq == 2
    assert parsed.status == 3
    assert parsed.name == "MESSAGE_NAME"
    assert parsed.fields == ["field1", "field2"]
    assert parsed.checksum == 123


def test_message_parser_event():
    """Test message parse as event."""
    parsed = MessageParser("01/!/003:MESSAGE_NAME:field1:field2:/123")
    assert parsed.device_id == "01"
    assert parsed.zone == 0
    assert parsed.seq == -1
    assert parsed.status == 3
    assert parsed.name == "MESSAGE_NAME"
    assert parsed.fields == ["field1", "field2"]
    assert parsed.checksum == 123


def test_message_parser_request():
    """Test message parse when message is request."""
    parsed = MessageParser("01/1/GET_MESSAGE_NAME:field1:field2:/123", True)
    assert parsed.device_id == "01"
    assert parsed.zone == 0
    assert parsed.seq == 1
    assert parsed.status == 0
    assert parsed.name == "GET_MESSAGE_NAME"
    assert parsed.fields == ["field1", "field2"]
    assert parsed.checksum == 0


def test_message_parser_device_id():
    """Test message parser device_id."""
    parsed = MessageParser("01/2/003:MESSAGE_NAME:/123")
    assert parsed.device_id == "01"
    assert parsed.zone == 0
    parsed = MessageParser("01.02/2/003:MESSAGE_NAME:/123")
    assert parsed.device_id == "01"
    assert parsed.zone == 2
    parsed = MessageParser("#0A123F12/2/003:MESSAGE_NAME:/123")
    assert parsed.device_id == "#0A123F12"
    assert parsed.zone == 0
    parsed = MessageParser("#0A123F12.02/2/003:MESSAGE_NAME:/123")
    assert parsed.device_id == "#0A123F12"
    assert parsed.zone == 2


@pytest.mark.parametrize(
    ("message", "code"),
    [
        # Device id
        ("1/2/003:MESSAGE_NAME:/123", const.ERROR_INVALID_DEVICE),
        ("001/2/003:MESSAGE_NAME:/123", const.ERROR_INVALID_DEVICE),
        ("aa/2/003:MESSAGE_NAME:/123", const.ERROR_INVALID_DEVICE),
        ("/2/003:MESSAGE_NAME:/123", const.ERROR_INVALID_DEVICE),
        ("01./2/003:MESSAGE_NAME:/123", const.ERROR_INVALID_DEVICE),
        ("01.0a/2/003:MESSAGE_NAME:/123", const.ERROR_INVALID_DEVICE),
        # Sequence number
        ("01//003:MESSAGE_NAME:/123", const.ERROR_INVALID_SEQ_NUMBER),
        ("01/22/003:MESSAGE_NAME:/123", const.ERROR_INVALID_SEQ_NUMBER),
        ("01/aa/003:MESSAGE_NAME:/123", const.ERROR_INVALID_SEQ_NUMBER),
        # Status
        ("01/2/0001:MESSAGE_NAME:/123", const.ERROR_UNDETERMINED_ERROR),
        ("01/2/01:MESSAGE_NAME:/123", const.ERROR_UNDETERMINED_ERROR),
        ("01/2/aaa:MESSAGE_NAME:/123", const.ERROR_UNDETERMINED_ERROR),
        ("01/2/:MESSAGE_NAME:/123", const.ERROR_UNDETERMINED_ERROR),
        # Name
        ("01/2/003:MESSAGE_NAME/123", const.ERROR_INVALID_REQUEST),
        ("01/2/003::/123", const.ERROR_INVALID_REQUEST),
        ("01/2/003:", const.ERROR_INVALID_REQUEST),
        # Fields
        ("01/2/000:MESSAGE_NAME:field/123", const.ERROR_INVALID_PARAMETER),
        ("01/2/000:MESSAGE_NAME:field", const.ERROR_INVALID_PARAMETER),
        # Checksum
        ("01/2/000:MESSAGE_NAME:/abc", const.ERROR_CHECKSUM_ERROR),
        ("01/2/000:MESSAGE_NAME:/", const.ERROR_CHECKSUM_ERROR),
    ],
)
def test_message_parser_errors(message: str, code: int):
    """Test each malformed message part is rejected with its specific error code."""
    with pytest.raises(MessageParseError) as err:
        MessageParser(message)
    assert err.value.code == code
    assert const.RESPONSE_ERROR[code] in str(err.value)


def test_message_parser_seq():
    """Test message parser seq."""
    parsed = MessageParser("01/9/003:MESSAGE_NAME:/123")
    assert parsed.seq == 9
    parsed = MessageParser("01/!/003:MESSAGE_NAME:/123")
    assert parsed.seq == -1


def test_message_parser_status():
    """Test message parser status."""
    parsed = MessageParser("01/0/999:MESSAGE_NAME:/123")
    assert parsed.status == 999


def test_message_parser_name():
    """Test message parser name."""
    parsed = MessageParser("01/2/003:MESSAGE_NAME_123:/123")
    assert parsed.name == "MESSAGE_NAME_123"


def test_message_parser_field_decoding():
    """Test message parser field decoding."""
    parsed = MessageParser("01/2/003:MESSAGE_NAME:f\\d225ncy:/123")
    assert parsed.fields == ["fáncy"]
    parsed = MessageParser("01/2/003:MESSAGE_NAME:f\\\\d225ncy:/123")
    assert parsed.fields == ["f\\d225ncy"]
    parsed = MessageParser("01/2/003:MESSAGE_NAME:colon\\:separated:/123")
    assert parsed.fields == ["colon:separated"]
    parsed = MessageParser("01/2/003:MESSAGE_NAME:forward\\/slash:/123")
    assert parsed.fields == ["forward/slash"]
    parsed = MessageParser("01/2/003:MESSAGE_NAME:back\\\\slash:/123")
    assert parsed.fields == ["back\\slash"]
    parsed = MessageParser("01/2/003:MESSAGE_NAME:new\\nline:/123")
    assert parsed.fields == ["new\nline"]
    parsed = MessageParser("01/2/003:MESSAGE_NAME:new\\\nline:/123")
    assert parsed.fields == ["new\nline"]
    parsed = MessageParser("01/2/003:MESSAGE_NAME:new\\\rline:/123")
    assert parsed.fields == ["new\rline"]
    parsed = MessageParser("01/2/003:MESSAGE_NAME:tab\\tbed:car\\rriage:/123")
    assert parsed.fields == ["tab\tbed", "car\rriage"]


def test_message_parser_empty_name():
    """Test message parser with empty name."""
    parsed = MessageParser("01/2/000:/123")
    assert parsed.device_id == "01"
    assert parsed.zone == 0
    assert parsed.seq == 2
    assert parsed.status == 0
    assert parsed.name == ""
    assert len(parsed.fields) == 0
    assert parsed.checksum == 123


def test_message_response_with_empty_name():
    """Test message response with empty name"""
    message = Response(MessageParser("01/2/999:/123"))
    assert message.device_id == "01"
    assert message.zone == 0
    assert message.seq == 2
    assert message.status == 999
    assert message.fields == []
    assert message.is_event is False
    assert message.is_error is True
    assert message.error == const.RESPONSE_ERROR[message.status]
    assert str(message) == "01/2/999:/123"


def test_message_response_from_command():
    """Test message response from command."""
    message = Response.factory("01/2/000:AVAILABLE_DEVICES:01:02:/123")
    assert isinstance(message, messages.AvailableDevices)
    assert message.type == messages.MESSAGE_TYPE_RESPONSE
    assert message.device_id == "01"
    assert message.zone == 0
    assert message.seq == 2
    assert message.status == 0
    assert message.name == "AVAILABLE_DEVICES"
    assert message.fields == ["01", "02"]
    assert message.is_event is False
    assert message.is_error is False
    assert str(message) == "01/2/000:AVAILABLE_DEVICES:01:02:/123"


def test_message_response_from_event():
    """Test message response from event."""
    message = Response.factory("01/!/000:AVAILABLE_DEVICES:01:02:/123")
    assert isinstance(message, messages.AvailableDevices)
    assert message.type == messages.MESSAGE_TYPE_EVENT
    assert message.device_id == "01"
    assert message.zone == 0
    assert message.seq == -1
    assert message.status == 0
    assert message.name == "AVAILABLE_DEVICES"
    assert message.fields == ["01", "02"]
    assert message.is_event is True
    assert message.is_error is False
    assert str(message) == "01/!/000:AVAILABLE_DEVICES:01:02:/123"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("15", "720p23976_16:9"),
        ("16", "720p24_16:9"),
        ("17", "1080p23976_16:9"),
        ("18", "1080p24_16:9"),
        ("99", const.VIDEO_MODE_NONE),
    ],
)
def test_video_mode(code: str, expected: str) -> None:
    """Read the HDMI mode independently of the analog outputs."""
    message = Response.factory(f"01/!/000:VIDEO_MODE:02:02:{code}:/123")
    assert isinstance(message, messages.VideoMode)
    assert message.field == expected


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("04", const.VIDEO_COLOR_EOTF_UNKNOWN),
        ("05", "dolby_vision"),
        ("06", "dolby_vision_low_latency"),
        ("99", const.VIDEO_COLOR_EOTF_UNKNOWN),
    ],
)
def test_video_color_eotf(code: str, expected: str) -> None:
    """Decode both Dolby Vision encodings and tolerate unassigned codes."""
    message = Response.factory(f"01/!/000:VIDEO_COLOR:{code}:04:30:02:/123")
    assert isinstance(message, messages.VideoColor)
    assert message.field_eotf == expected


def test_unknown_video_color_fields() -> None:
    """Keep a known EOTF when other color codes are unrecognized."""
    message = Response.factory("01/!/000:VIDEO_COLOR:01:99:99:99:/123")
    assert isinstance(message, messages.VideoColor)
    assert message.field_eotf == const.VIDEO_COLOR_EOTF_SDR
    assert message.field_space == const.VIDEO_COLOR_SPACE_DEFAULT
    assert message.field_depth == const.VIDEO_COLOR_DEPTH_UNKNOWN
    assert message.field_sampling == const.VIDEO_COLOR_SAMPLING_NONE


def test_message_response_with_error_status():
    """Test message response with error status."""
    message = Response.factory("01/2/003:AVAILABLE_DEVICES:01:02:/123")
    assert isinstance(message, messages.AvailableDevices)
    assert message.type == messages.MESSAGE_TYPE_RESPONSE
    assert message.device_id == "01"
    assert message.zone == 0
    assert message.seq == 2
    assert message.status == 3
    assert message.name == "AVAILABLE_DEVICES"
    assert message.fields == ["01", "02"]
    assert message.is_event is False
    assert message.is_error is True
    assert message.error == const.RESPONSE_ERROR[message.status]
    assert str(message) == "01/2/003:AVAILABLE_DEVICES:01:02:/123"


def test_message_response_with_parse_error():
    """Test message response with parse error."""
    with pytest.raises(MessageParseError) as err:
        Response.factory("ERR/2/003:AVAILABLE_DEVICES:01:02:/123")
    assert const.RESPONSE_ERROR[const.ERROR_INVALID_DEVICE] in str(err.value)


def test_message_request():
    """Test message request."""
    message = Request()
    assert message.device_id == "01"
    assert message.zone == 0
    assert message.seq == -1
    assert message.status == 0
    assert message.fields == []
    assert message.type == MESSAGE_TYPE_REQUEST


def test_message_request_with_fields():
    """Test message request."""
    message = Request(0, ["field1", "field2"])
    assert message.device_id == "01"
    assert message.zone == 0
    assert message.seq == -1
    assert message.status == 0
    assert message.fields == ["field1", "field2"]
    assert message.type == MESSAGE_TYPE_REQUEST


def test_request_serializes_zone_and_updated_sequence():
    """Serialization reflects the target zone and the current sequence."""
    request = messages.GetAvailableDevices(zone=2, device_id="#144B")
    assert str(request) == "#144B.02/!/GET_AVAILABLE_DEVICES:"
    request.seq = 4
    assert str(request) == "#144B.02/4/GET_AVAILABLE_DEVICES:"


def test_message_get_available_devices():
    """Test message request as GET_AVAILABLE_DEVICES."""
    message = messages.GetAvailableDevices()
    message.seq = 2
    assert message.device_id == "01"
    assert message.zone == 0
    assert message.seq == 2
    assert message.status == 0
    assert message.name == "GET_AVAILABLE_DEVICES"
    assert message.fields == []
    assert str(message) == "01/2/GET_AVAILABLE_DEVICES:"


def test_user_defined_event_parsing():
    """Test message response with USER_DEFINED_EVENT."""
    resp = Response.factory("01/!/000:USER_DEFINED_EVENT:VOLUME_UP:/123")
    assert isinstance(resp, UserDefinedEvent)
    assert resp.name == "USER_DEFINED_EVENT"
    assert resp.fields == ["VOLUME_UP"]

    resp = Response.factory("01/!/000:USER_DEFINED_EVENT:SET_VOLUME_LEVEL=28:/123")
    assert isinstance(resp, UserDefinedEvent)
    assert resp.name == "USER_DEFINED_EVENT"
    assert resp.fields == ["SET_VOLUME_LEVEL", "28"]


@pytest.mark.parametrize("escape", [r"\d12x", r"\d12"])
def test_malformed_decimal_escape(escape):
    """Bad decimal escapes are parse errors, not connection failures."""
    with pytest.raises(MessageParseError):
        MessageParser(f"01/0/000:TEST:{escape}:/1")
