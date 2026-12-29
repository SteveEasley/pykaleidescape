"""Classes providing virtualized access to hardware devices."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeVar, cast

from . import const
from . import message as messages
from ._version import __version__
from .connection import Connection
from .dispatcher import Dispatcher
from .error import MessageError, RequestNotSentError, RequestOutcomeUnknownError

_LOGGER = logging.getLogger(__name__)

T = TypeVar("T")


def _cast(typ: type[T], result: object) -> T:  # pylint: disable=unused-argument
    """Shorthand for cast to reduce verbosity in multi-result unpacking."""
    return cast(T, result)


if TYPE_CHECKING:
    from .dispatcher import Signal
    from .message import Request, Response

    RequestT = TypeVar("RequestT", bound=Request)


class Device:
    """Class representing hardware.

    Provide commands for changing the state of the device. Also handles mirroring
    device state by monitoring system events.
    """

    def __init__(
        self,
        host: str,
        *,
        port: int = const.DEFAULT_PROTOCOL_PORT,
        timeout: float = const.DEFAULT_PROTOCOL_TIMEOUT,
        reconnect: bool = True,
        reconnect_delay: float = const.DEFAULT_RECONNECT_DELAY,
    ) -> None:
        """Initialize device."""
        self._host = host
        self._port = port
        self._timeout = timeout
        self._reconnect_enabled = reconnect
        self._reconnect_delay = reconnect_delay

        self._dispatcher = Dispatcher()
        self._connection = Connection(
            self._dispatcher, self._handle_event, on_reconnect=self._on_reconnect
        )

        self.system = System()
        self.power = Power()
        self.osd = OSD()
        self.movie = Movie()
        self.automation = Automation()

        self._signal: Signal | None = None

    async def connect(self) -> None:
        """Connect to hardware."""
        if self.is_connected:
            return

        # Convert hostname to ip (if not already)
        self._host = await Connection.resolve(self._host)

        await self._connection.connect(
            self._host,
            port=self._port,
            timeout=self._timeout,
            reconnect=self._reconnect_enabled,
            reconnect_delay=self._reconnect_delay,
        )

        results = await asyncio.gather(
            self._get_device_info(),
            self._get_system_version(),
            self._get_device_type_name(),
            self._get_num_zones(),
            self._get_device_power_state(),
            self._get_system_readiness_state(),
        )

        self._update_device_info(cast(messages.DeviceInfo, results[0]))
        self._update_system_version(cast(messages.SystemVersion, results[1]))
        self._update_device_type_name(cast(messages.DeviceTypeName, results[2]))
        self._update_num_zones(cast(messages.NumZones, results[3]))
        self._update_device_power_state(cast(messages.DevicePowerState, results[4]))
        self._update_system_readiness_state(
            cast(messages.SystemReadinessState, results[5])
        )

        if self.is_movie_player:
            # Server only devices don't support this call
            self._update_friendly_name(await self._get_friendly_name())

        await self._send_syslog_identification()

        await self._refresh_state()

    async def _send_syslog_identification(self) -> None:
        """Send module identification to syslog for Kaleidescape support."""
        await self._send(
            messages.SendToSyslog,
            0,
            ["INFORMATION", f"pykaleidescape version {__version__}"],
        )

    async def disconnect(self) -> None:
        """Disconnect from hardware."""
        await self._connection.disconnect()

    async def _on_reconnect(self) -> None:
        """Refresh device state after auto-reconnect."""
        results = await asyncio.gather(
            self._get_device_power_state(),
            self._get_system_readiness_state(),
        )
        self._update_device_power_state(cast(messages.DevicePowerState, results[0]))
        self._update_system_readiness_state(
            cast(messages.SystemReadinessState, results[1])
        )
        await self._refresh_state(require_answers=True)

    async def refresh(self) -> None:
        """Sync device state, connecting first if needed."""
        if not self.is_connected:
            await self.connect()
            return

        await self._refresh_state()

    # noinspection PyTypeChecker
    async def _refresh_state(self, *, require_answers: bool = False) -> None:
        """Sync device state over the current connection, never opening one.

        With require_answers, raise once the answered queries are applied if one
        got no answer; a refusal is an answer.
        """
        if self.power.state != const.DEVICE_POWER_STATE_ON or self.is_server_only:
            return

        results = await asyncio.gather(
            self._get_ui_state(),
            self._get_highlighted_selection(),
            self._get_play_status(),
            self._get_movie_location(),
            self._get_screen_mask(),
            self._get_screen_mask2(),
            self._get_cinemascape_mode(),
            self._get_video_mode(),
            self._get_video_color(),
            return_exceptions=True,
        )

        if not isinstance(results[0], BaseException):
            self._update_ui_state(_cast(messages.UiState, results[0]))
        else:
            _LOGGER.warning("Refresh query failed: %s", results[0])

        if not isinstance(results[1], BaseException):
            self._update_highlighted_selection(
                _cast(messages.HighlightedSelection, results[1])
            )
        else:
            _LOGGER.warning("Refresh query failed: %s", results[1])

        if not isinstance(results[2], BaseException):
            self._update_play_status(_cast(messages.PlayStatus, results[2]))
        else:
            _LOGGER.warning("Refresh query failed: %s", results[2])

        if not isinstance(results[3], BaseException):
            self._update_movie_location(_cast(messages.MovieLocation, results[3]))
        else:
            _LOGGER.warning("Refresh query failed: %s", results[3])

        if not isinstance(results[4], BaseException):
            self._update_screen_mask(_cast(messages.ScreenMask, results[4]))
        else:
            _LOGGER.warning("Refresh query failed: %s", results[4])

        if not isinstance(results[5], BaseException):
            self._update_screen_mask2(_cast(messages.ScreenMask2, results[5]))
        else:
            _LOGGER.warning("Refresh query failed: %s", results[5])

        if not isinstance(results[6], BaseException):
            self._update_cinemascape_mode(_cast(messages.CinemascapeMode, results[6]))
        else:
            _LOGGER.warning("Refresh query failed: %s", results[6])

        if not isinstance(results[7], BaseException):
            self._update_video_mode(_cast(messages.VideoMode, results[7]))
        else:
            _LOGGER.warning("Refresh query failed: %s", results[7])

        # Only Strato and Alto movie zones support GET_VIDEO_COLOR.
        if not isinstance(results[8], BaseException):
            self._update_video_color(_cast(messages.VideoColor, results[8]))
        elif not (
            isinstance(results[8], MessageError)
            and results[8].code == const.ERROR_INVALID_REQUEST
        ):
            _LOGGER.warning("Refresh query failed: %s", results[8])

        if require_answers:
            for result in results:
                if isinstance(result, RequestNotSentError | RequestOutcomeUnknownError):
                    raise result

        if self.movie.play_status == const.PLAY_STATUS_NONE:
            self._update_content_details()
        elif self.osd.highlighted:
            res1 = await self.get_content_details(self.osd.highlighted)
            self._update_content_details(cast(messages.ContentDetailsOverview, res1))

        if self.automation.cinemascape_mode != const.CINEMASCAPE_MODE_NONE:
            res2 = await self._get_cinemascape_mask()
            self._update_cinemascape_mask(cast(messages.CinemascapeMask, res2))

    async def get_system_pairing_info(self) -> messages.SystemPairingInfo:
        """Return a list the serial numbers in the system."""
        res = await self._send(messages.GetSystemPairingInfo)
        return cast(messages.SystemPairingInfo, res)

    async def get_friendly_system_name(self) -> str:
        """Return friendly system name."""
        res = await self._send(messages.GetFriendlySystemName)
        return cast(messages.FriendlySystemName, res).field

    async def get_available_serial_numbers(self) -> list[str]:
        """Return a list the serial numbers in the system."""
        res = await self._send(messages.GetAvailableDevicesBySerialNumber)
        return (cast(messages.AvailableDevicesBySerialNumber, res)).field

    async def get_available_devices(self) -> list[str]:
        """Return a list of cpdid's in the system that have cpdid's assigned."""
        res = await self._send(messages.GetAvailableDevices)
        return (cast(messages.AvailableDevices, res)).field

    async def leave_standby(self) -> None:
        """Send leave standby command."""
        await self._send(messages.LeaveStandby)

    async def enter_standby(self) -> None:
        """Send enter standby command."""
        await self._send(messages.EnterStandby)

    async def play(self) -> None:
        """Send play command."""
        await self._send(messages.Play)

    async def pause(self) -> None:
        """Send pause command."""
        await self._send(messages.Pause)

    async def stop(self) -> None:
        """Send stop command."""
        await self._send(messages.Stop)

    async def next(self) -> None:
        """Send next command."""
        await self._send(messages.Next)

    async def previous(self) -> None:
        """Send previous command."""
        await self._send(messages.Previous)

    async def replay(self) -> None:
        """Send replay command."""
        await self._send(messages.Replay)

    async def scan_forward(self) -> None:
        """Send scan_forward command."""
        await self._send(messages.ScanForward)

    async def scan_reverse(self) -> None:
        """Send scan_reverse command."""
        await self._send(messages.ScanReverse)

    async def select(self) -> None:
        """Send select command."""
        await self._send(messages.Select)

    async def up(self) -> None:  # pylint: disable=invalid-name
        """Send up command."""
        await self._send(messages.Up)

    async def down(self) -> None:
        """Send down command."""
        await self._send(messages.Down)

    async def left(self) -> None:
        """Send left command."""
        await self._send(messages.Left)

    async def right(self) -> None:
        """Send right command."""
        await self._send(messages.Right)

    async def cancel(self) -> None:
        """Send cancel command."""
        await self._send(messages.Cancel)

    async def status_and_settings(self) -> None:
        """Send status_and_settings command."""
        await self._send(messages.StatusAndSettings)

    async def intermission_toggle(self) -> None:
        """Send intermission_toggle command."""
        await self._send(messages.IntermissionToggle)

    async def go_movie_list(self) -> None:
        """Send go_movie_list command."""
        await self._send(messages.GoMovieList)

    async def go_movie_collections(self) -> None:
        """Send go_movie_collections command."""
        await self._send(messages.GoMovieCollections)

    async def go_movie_collection(self, name: str) -> None:
        """Display the movie collection with the exact given name."""
        await self._send(messages.GoMovieCollection, 0, [name])

    async def go_movies(self) -> None:
        """Send go_movies command."""
        await self._send(messages.GoMovies)

    async def go_movie_covers(self) -> None:
        """Send go_movie_covers command."""
        await self._send(messages.GoMovieCovers)

    async def go_movie_store(self) -> None:
        """Display the Movie Store."""
        await self._send(messages.GoMovieStore)

    async def go_screen_saver(self) -> None:
        """Display the screen saver without interrupting playback."""
        await self._send(messages.GoScreenSaver)

    async def stop_screen_saver(self) -> None:
        """Dismiss the screen saver."""
        await self._send(messages.StopScreenSaver)

    async def menu_toggle(self) -> None:
        """Send menu toggle command."""
        await self._send(messages.MenuToggle)

    async def play_or_pause(self) -> None:
        """Send PLAY_OR_PAUSE command."""
        await self._send(messages.PlayOrPause)

    async def pause_on(self) -> None:
        """Send PAUSE_ON command."""
        await self._send(messages.PauseOn)

    async def pause_off(self) -> None:
        """Send PAUSE_OFF command."""
        await self._send(messages.PauseOff)

    async def page_up(self) -> None:
        """Send PAGE_UP command."""
        await self._send(messages.PageUp)

    async def page_down(self) -> None:
        """Send PAGE_DOWN command."""
        await self._send(messages.PageDown)

    async def details(self) -> None:
        """Send DETAILS command."""
        await self._send(messages.Details)

    async def go_search(self) -> None:
        """Send GO_SEARCH command."""
        await self._send(messages.GoSearch)

    async def get_user_input(self) -> messages.UserInput:
        """Return the current input type, prompt text, and entry."""
        res = await self._send(messages.GetUserInput)
        return cast(messages.UserInput, res)

    async def keyboard_literal(self, character: str) -> None:
        """Send one printable ASCII character to the onscreen keyboard."""
        if len(character) != 1 or not 32 <= ord(character) <= 126:
            raise ValueError("Character must be one printable ASCII character")
        await self._send(messages.KeyboardLiteral, 0, [character])

    async def backspace(self) -> None:
        """Delete the last character from the current user input."""
        await self._send(messages.Backspace)

    async def set_user_input_entry(self, entry: str) -> None:
        """Replace the complete input entry on a Strato or Alto player."""
        await self._send(messages.SetUserInputEntry, 0, [entry])

    async def menu_on(self) -> None:
        """Send KALEIDESCAPE_MENU_ON command."""
        await self._send(messages.MenuOn)

    async def menu_off(self) -> None:
        """Send KALEIDESCAPE_MENU_OFF command."""
        await self._send(messages.MenuOff)

    async def back(self) -> None:
        """Send BACK (the CANCEL command is its protocol alias)."""
        await self.cancel()

    async def set_volume_capabilities(self, value: int) -> None:
        """Send volume capabilities event."""
        if not isinstance(value, int) or isinstance(value, bool):
            raise TypeError("Value must be an integer")
        if value < 0 or value > 31:
            raise ValueError("Value must be between 0 and 31 inclusive")
        await self.send_event(
            const.USER_DEFINED_EVENT_VOLUME_CAPABILITIES + f"={value}"
        )

    async def set_volume_level(self, level: int) -> None:
        """Send volume level event."""
        if not isinstance(level, int) or isinstance(level, bool):
            raise TypeError("Level must be an integer")
        if level < 0 or level > 100:
            raise ValueError("Level must be between 0 and 100 inclusive")
        await self.send_event(f"{const.USER_DEFINED_EVENT_VOLUME_LEVEL}={level}")

    async def set_volume_muted(self, muted: bool) -> None:
        """Send volume muted event."""
        if not isinstance(muted, bool):
            raise TypeError("Muted must be a boolean")
        await self.send_event(
            const.USER_DEFINED_EVENT_MUTE_ON_FB
            if muted
            else const.USER_DEFINED_EVENT_MUTE_OFF_FB
        )

    async def send_event(self, value: str) -> None:
        """Send user defined event."""
        await self._send(messages.SendEvent, 0, [value])

    async def _get_device_info(self) -> messages.DeviceInfo:
        """Return device info."""
        res = await self._send(messages.GetDeviceInfo)
        return cast(messages.DeviceInfo, res)

    def _update_device_info(self, res: messages.DeviceInfo) -> None:
        self.system.serial_number = res.field_serial_number
        self.system.cpdid = res.field_cpdid
        self.system.ip_address = res.field_ip

    async def _get_system_version(self) -> messages.SystemVersion:
        """Return system version."""
        res = await self._send(messages.GetSystemVersion)
        return cast(messages.SystemVersion, res)

    def _update_system_version(self, res: messages.SystemVersion) -> None:
        self.system.protocol = res.field_protocol
        self.system.kos_version = res.field_kos

    async def _get_num_zones(self) -> messages.NumZones:
        """Return number of zones."""
        res = await self._send(messages.GetNumZones)
        return cast(messages.NumZones, res)

    def _update_num_zones(self, res: messages.NumZones) -> None:
        self.system.movie_zones = res.field_movie_zones
        self.system.music_zones = res.field_music_zones

    async def _get_device_type_name(self) -> messages.DeviceTypeName:
        """Return device type name."""
        res = await self._send(messages.GetDeviceTypeName)
        return cast(messages.DeviceTypeName, res)

    def _update_device_type_name(self, res: messages.DeviceTypeName) -> None:
        self.system.type = res.field

    async def _get_device_power_state(self) -> messages.DevicePowerState:
        """Return power state."""
        res = await self._send(messages.GetDevicePowerState)
        return cast(messages.DevicePowerState, res)

    def _update_device_power_state(self, res: messages.DevicePowerState) -> None:
        self.power.state = res.field_power
        self.power.zone = res.field_zone

    async def _get_system_readiness_state(self) -> messages.SystemReadinessState:
        """Return readiness state."""
        res = await self._send(messages.GetSystemReadinessState)
        return cast(messages.SystemReadinessState, res)

    def _update_system_readiness_state(
        self, res: messages.SystemReadinessState
    ) -> None:
        self.power.readiness = res.field

    async def _get_friendly_name(self) -> messages.FriendlyName:
        """Return friendly name."""
        res = await self._send(messages.GetFriendlyName)
        return cast(messages.FriendlyName, res)

    def _update_friendly_name(self, res: messages.FriendlyName) -> None:
        self.system.friendly_name = res.field

    async def _get_ui_state(self) -> messages.UiState:
        """Return ui state."""
        res = await self._send(messages.GetUiState)
        return cast(messages.UiState, res)

    def _update_ui_state(self, res: messages.UiState) -> None:
        self.osd.ui_screen = res.field_screen
        self.osd.ui_popup = res.field_popup
        self.osd.ui_dialog = res.field_dialog
        self.osd.ui_screensaver = res.field_screensaver

    async def _get_playing_title_name(self) -> messages.PlayingTitleName:
        """Return playing title name."""
        res = await self._send(messages.GetPlayingTitleName)
        return cast(messages.PlayingTitleName, res)

    def _update_playing_title_name(self, res: messages.PlayingTitleName) -> None:
        self.osd.title_name = res.field

    async def _get_highlighted_selection(self) -> messages.HighlightedSelection:
        """Return highlighted selection."""
        res = await self._send(messages.GetHighlightedSelection)
        return cast(messages.HighlightedSelection, res)

    def _update_highlighted_selection(self, res: messages.HighlightedSelection) -> None:
        self.osd.highlighted = res.field

    async def _get_play_status(self) -> messages.PlayStatus:
        """Return play status."""
        res = await self._send(messages.GetPlayStatus)
        return cast(messages.PlayStatus, res)

    def _update_play_status(self, res: messages.PlayStatus) -> None:
        self.movie.play_status = res.field_play_status
        self.movie.play_speed = res.field_play_speed
        self.movie.title_number = res.field_title_number
        self.movie.title_length = res.field_title_length
        self.movie.title_location = res.field_title_location
        self.movie.chapter_number = res.field_chapter_number
        self.movie.chapter_length = res.field_chapter_length
        self.movie.chapter_location = res.field_chapter_location

    async def get_content_details(
        self, handle: str, passcode: str | None = None
    ) -> messages.ContentDetailsOverview:
        """Return content details for the currently selected title."""
        responses: list[Response] = await self._send_multi(
            messages.GetContentDetails, 0, [handle, passcode if passcode else ""]
        )
        overview = cast(messages.ContentDetailsOverview, responses[0])
        for response in responses[1:]:
            overview.details.update(cast(messages.ContentDetails, response).field)
        return overview

    def _update_content_details(
        self, res: messages.ContentDetailsOverview | None = None
    ) -> None:
        self.movie.handle = res.field_handle if res else ""
        self.movie.title = res.field_title if res else ""
        self.movie.cover = res.field_cover_url if res else ""
        self.movie.cover_hires = res.field_hires_cover_url if res else ""
        self.movie.rating = res.field_rating if res else ""
        self.movie.rating_reason = res.field_rating_reason if res else ""
        self.movie.year = res.field_year if res else ""
        self.movie.runtime = res.field_running_time if res else "0"
        self.movie.actors = res.field_actors if res else []
        self.movie.director = res.field_director if res else ""
        self.movie.directors = res.field_directors if res else []
        self.movie.genre = res.field_genre if res else ""
        self.movie.genres = res.field_genres if res else []
        self.movie.synopsis = res.field_synopsis if res else ""
        self.movie.color = res.field_color_description if res else ""
        self.movie.country = res.field_country if res else ""
        self.movie.aspect_ratio = res.field_aspect_ratio if res else ""

    async def _get_movie_location(self) -> messages.MovieLocation:
        """Return movie location."""
        res = await self._send(messages.GetMovieLocation)
        return cast(messages.MovieLocation, res)

    def _update_movie_location(self, res: messages.MovieLocation) -> None:
        self.automation.movie_location = res.field

    async def _get_movie_media_type(self) -> messages.MovieMediaType:
        """Return movie media type."""
        res = await self._send(messages.GetMovieMediaType)
        return cast(messages.MovieMediaType, res)

    def _update_movie_media_type(self, res: messages.MovieMediaType) -> None:
        self.movie.media_type = res.field

    async def _get_video_color(self) -> messages.VideoColor:
        """Return video color."""
        res = await self._send(messages.GetVideoColor)
        return cast(messages.VideoColor, res)

    def _update_video_color(self, res: messages.VideoColor) -> None:
        self.automation.video_color_eotf = res.field_eotf
        self.automation.video_color_space = res.field_space
        self.automation.video_color_depth = res.field_depth
        self.automation.video_color_sampling = res.field_sampling

    async def _get_video_mode(self) -> messages.VideoMode:
        """Return video mode."""
        res = await self._send(messages.GetVideoMode)
        return cast(messages.VideoMode, res)

    def _update_video_mode(self, res: messages.VideoMode) -> None:
        self.automation.video_mode = res.field

    async def _get_screen_mask(self) -> messages.ScreenMask:
        """Return screen mask."""
        res = await self._send(messages.GetScreenMask)
        return cast(messages.ScreenMask, res)

    def _update_screen_mask(self, res: messages.ScreenMask) -> None:
        self.automation.screen_mask_ratio = res.field_image_ratio
        self.automation.screen_mask_top_trim_rel = res.field_top_trim_rel
        self.automation.screen_mask_bottom_trim_rel = res.field_bottom_trim_rel
        self.automation.screen_mask_conservative_ratio = res.field_conservative_ratio
        self.automation.screen_mask_top_mask_abs = res.field_top_mask_abs
        self.automation.screen_mask_bottom_mask_abs = res.field_bottom_mask_abs

    async def _get_screen_mask2(self) -> messages.ScreenMask2:
        """Return screen mask2."""
        res = await self._send(messages.GetScreenMask2)
        return cast(messages.ScreenMask2, res)

    def _update_screen_mask2(self, res: messages.ScreenMask2) -> None:
        self.automation.screen_mask2_top_mask_abs = res.field_top_mask_abs
        self.automation.screen_mask2_bottom_mask_abs = res.field_bottom_mask_abs
        self.automation.screen_mask2_top_calibrated = res.field_top_calibrated
        self.automation.screen_mask2_bottom_calibrated = res.field_bottom_calibrated

    async def _get_cinemascape_mode(self) -> messages.CinemascapeMode:
        """Return cinemascape mode."""
        res = await self._send(messages.GetCinemascapeMode)
        return cast(messages.CinemascapeMode, res)

    def _update_cinemascape_mode(self, res: messages.CinemascapeMode) -> None:
        self.automation.cinemascape_mode = res.field

    async def _get_cinemascape_mask(self) -> messages.CinemascapeMask:
        """Return cinemascape mask."""
        res = await self._send(messages.GetCinemascapeMask)
        return cast(messages.CinemascapeMask, res)

    def _update_cinemascape_mask(self, res: messages.CinemascapeMask) -> None:
        self.automation.cinemascape_mask = res.field

    async def _send(
        self, request: type[RequestT], zone: int = 0, fields: list[str] | None = None
    ) -> Response:
        """Send request to hardware, returning a single response."""
        res = await self._send_multi(request, zone, fields)
        assert len(res) == 1
        return res[0]

    async def _send_multi(
        self, request: type[RequestT], zone: int = 0, fields: list[str] | None = None
    ) -> list[Response]:
        """Send request to hardware, returning one or more responses."""
        req = request(zone, fields)
        return await req.send(self._connection)

    async def _handle_event(self, response: Response) -> None:
        """Handle events sent by hardware."""

        # System
        if isinstance(response, messages.DevicePowerState):
            self._update_device_power_state(response)
            await self._refresh_state()
        elif isinstance(response, messages.SystemReadinessState):
            self._update_system_readiness_state(response)
        elif isinstance(response, messages.FriendlyName):
            self._update_friendly_name(response)

        # OSD
        elif isinstance(response, messages.UiState):
            self._update_ui_state(response)
        elif isinstance(response, messages.PlayingTitleName):
            self._update_playing_title_name(response)
        elif isinstance(response, messages.HighlightedSelection):
            self._update_highlighted_selection(response)

        # Movie
        elif isinstance(response, messages.PlayStatus):
            old_mode = self.movie.play_status
            self._update_play_status(response)
            if (
                self.power.state == const.DEVICE_POWER_STATE_ON
                and self.movie.play_status != const.PLAY_STATUS_NONE
            ):
                if old_mode == const.PLAY_STATUS_NONE or old_mode is None:
                    highlighted = self.osd.highlighted
                    if highlighted:
                        res = await self.get_content_details(highlighted)
                        self._update_content_details(
                            cast(messages.ContentDetailsOverview, res)
                        )
            elif self.movie.title:
                self._update_content_details()
        elif isinstance(response, messages.MovieMediaType):
            self._update_movie_media_type(response)

        # Automation
        elif isinstance(response, messages.MovieLocation):
            self._update_movie_location(response)
        elif isinstance(response, messages.VideoColor):
            self._update_video_color(response)
        elif isinstance(response, messages.VideoMode):
            self._update_video_mode(response)
        elif isinstance(response, messages.ScreenMask):
            self._update_screen_mask(response)
        elif isinstance(response, messages.ScreenMask2):
            self._update_screen_mask2(response)
        elif isinstance(response, messages.CinemascapeMode):
            self._update_cinemascape_mode(response)
        elif isinstance(response, messages.CinemascapeMask):
            self._update_cinemascape_mask(response)

        self._dispatcher.send(response.name, response.fields)

    @property
    def dispatcher(self) -> Dispatcher:
        """Return dispatcher instance."""
        return self._dispatcher

    @property
    def connection(self) -> Connection:
        """Return connection instance."""
        return self._connection

    @property
    def host(self) -> str:
        """Return connection host."""
        return self._host

    @property
    def port(self) -> int:
        """Return connection port."""
        return self._port

    @property
    def serial_number(self) -> str:
        """Return hardware's serial number."""
        return self.system.serial_number

    @property
    def is_connected(self) -> bool:
        """Return current state of the connection."""
        return self._connection.state == const.STATE_CONNECTED

    @property
    def is_server_only(self) -> bool:
        """Return if device has no movie zone (Terra, 1U, 3U, etc)."""
        return self.system.movie_zones == 0

    @property
    def is_movie_player(self) -> bool:
        """Return if device has a movie zone."""
        return self.system.movie_zones > 0

    @property
    def is_music_player(self) -> bool:
        """Return if device has a music zone."""
        return self.system.music_zones - self.system.movie_zones > 0


@dataclass
class System:
    """System related properties."""

    ip_address: str = ""
    serial_number: str = ""
    cpdid: str = ""
    type: str = ""
    protocol: int = 0
    kos_version: str = ""
    friendly_name: str = ""
    movie_zones: int = 0
    music_zones: int = 0


@dataclass
class Power:
    """Power related state."""

    state: str = ""
    readiness: str = ""
    zone: list[str] | None = None


@dataclass
class OSD:
    """On Screen Display related state."""

    ui_screen: str = const.UI_STATE_SCREEN_UNKNOWN
    ui_popup: str = const.UI_STATE_POPUP_NONE
    ui_dialog: str = const.UI_STATE_DIALOG_NONE
    ui_screensaver: str = const.UI_STATE_SAVER_INACTIVE
    title_name: str = ""
    highlighted: str = ""


@dataclass
class Movie:
    """Movie media related state."""

    handle: str = ""
    title: str = ""
    cover: str = ""
    cover_hires: str = ""
    rating: str = ""
    rating_reason: str = ""
    year: str = ""
    runtime: str = ""
    actors: list[str] | None = None
    director: str = ""
    directors: list[str] | None = None
    genre: str = ""
    genres: list[str] | None = None
    synopsis: str = ""
    color: str = ""
    country: str = ""
    aspect_ratio: str = ""
    media_type: str = const.MOVIE_MEDIA_TYPE_NONE
    play_status: str = const.PLAY_STATUS_NONE
    play_speed: int = 0
    title_number: int = 0
    title_length: int = 0
    title_location: int = 0
    chapter_number: int = 0
    chapter_length: int = 0
    chapter_location: int = 0


@dataclass
class Automation:
    """Automation related state."""

    movie_location: str = const.MOVIE_LOCATION_NONE
    cinemascape_mask: int = 0
    cinemascape_mode: str = const.CINEMASCAPE_MODE_NONE
    video_mode: str = const.VIDEO_MODE_NONE
    video_color_eotf: str = const.VIDEO_COLOR_EOTF_UNKNOWN
    video_color_space: str = const.VIDEO_COLOR_SPACE_DEFAULT
    video_color_depth: str = const.VIDEO_COLOR_DEPTH_UNKNOWN
    video_color_sampling: str = const.VIDEO_COLOR_SAMPLING_NONE
    screen_mask_ratio: str = const.SCREEN_MASK_ASPECT_RATIO_NONE
    screen_mask_top_trim_rel: int = 0
    screen_mask_bottom_trim_rel: int = 0
    screen_mask_conservative_ratio: str = const.SCREEN_MASK_ASPECT_RATIO_NONE
    screen_mask_top_mask_abs: int = 0
    screen_mask_bottom_mask_abs: int = 0
    screen_mask2_top_mask_abs: int = 0
    screen_mask2_bottom_mask_abs: int = 0
    screen_mask2_top_calibrated: int = 0
    screen_mask2_bottom_calibrated: int = 0
