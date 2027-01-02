"""The player protocol of a RAAT endpoint."""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any, cast

from music_assistant_models.enums import (
    ContentType,
    IdentifierType,
    PlaybackState,
    PlayerFeature,
    ProtocolRole,
)
from music_assistant_models.errors import PlayerCommandFailed
from music_assistant_models.player import DeviceInfo, PlayerMedia

from music_assistant.constants import PlaybackMethod
from music_assistant.models.player_protocol import (
    PlayableFormat,
    PlayerProtocol,
    playable_formats_for,
)

from .device import DEFAULT_FORMAT, RaatDevice
from .link import LinkError, ScriptRefusedError
from .stream import LocalStream

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.media_items import AudioFormat

    from music_assistant.models.player import Player

    from .provider import RaatProvider
    from .sood import Endpoint

# seconds between the transport statuses sent while playing
STATUS_INTERVAL = 1.0
ARTWORK_SIZE = 500
# seconds between the checks whether a protocol made unavailable can come back
UNAVAILABLE_RECHECK_SECONDS = 60.0
# what the buttons of a device ask for, by the name of the control without separators
CONTROLS = {
    "play": "cmd_play",
    "pause": "cmd_pause",
    "playpause": "cmd_play_pause",
    "toggleplaypause": "cmd_play_pause",
    "stop": "cmd_stop",
    "next": "cmd_next_track",
    "nexttrack": "cmd_next_track",
    "skip": "cmd_next_track",
    "previous": "cmd_previous_track",
    "prev": "cmd_previous_track",
    "previoustrack": "cmd_previous_track",
    "back": "cmd_previous_track",
}


def to_device_volume(volume_level: int, state: dict[str, Any]) -> float:
    """
    Return the device volume for a level of 0..100.

    :param volume_level: The level.
    :param state: The volume state of the device: its min, max and step.
    """
    low, high = float(state.get("min", 0)), float(state.get("max", 100))
    step = float(state.get("step") or 1)
    value = low + (high - low) * max(0, min(100, volume_level)) / 100
    return min(high, max(low, round(value / step) * step))


def to_volume_level(state: dict[str, Any]) -> int | None:
    """
    Return the level of 0..100 of a device volume state.

    :param state: The volume state of the device.
    """
    try:
        low, high = float(state["min"]), float(state["max"])
        value = float(state["value"])
    except KeyError, TypeError, ValueError:
        return None
    if high <= low:
        return None
    return round((value - low) / (high - low) * 100)


def control_command(args: Any) -> str | None:
    """
    Return the player command a device button asks for, None for an unknown one.

    :param args: The arguments of the control event, as the device passes them.
    """
    if isinstance(args, dict):
        values = list(args.values())
    elif isinstance(args, list):
        values = args
    else:
        values = [args]
    for value in values:
        if isinstance(value, (dict, list)):
            if command := control_command(value):
                return command
        elif isinstance(value, str):
            name = "".join(char for char in value.lower() if char.isalpha())
            if name in CONTROLS:
                return CONTROLS[name]
    return None


def status_message(state: str, media: PlayerMedia | None, elapsed: float) -> dict[str, Any]:
    """
    Return the transport status a RAAT device shows.

    :param state: "playing", "paused", "loading" or "stopped".
    :param media: What plays.
    :param elapsed: Its position in seconds.
    """
    status: dict[str, Any] = {
        "state": state,
        "is_play_allowed": state != "playing",
        "is_pause_allowed": state == "playing",
        "is_seek_allowed": False,
        "is_next_allowed": True,
        "is_previous_allowed": True,
        "seek": round(elapsed),
    }
    if media is None:
        return status
    title = media.title or ""
    artist = media.artist or ""
    one_line = f"{title} - {artist}" if title and artist else title or artist
    now_playing: dict[str, Any] = {
        "one_line": one_line,
        "two_line_title": title,
        "two_line_subtitle": artist,
        "three_line_title": title,
        "three_line_subtitle": artist,
        "three_line_subsubtitle": media.album or "",
    }
    if media.duration:
        now_playing["length"] = round(media.duration)
    status["now_playing"] = now_playing
    return status


class RaatPlayer(PlayerProtocol):
    """A RAAT endpoint: an audio output of its device, or a player of its own."""

    _attr_role = ProtocolRole.AUDIO
    _attr_paused_position_reliable = True

    def __init__(self, provider: RaatProvider, protocol_id: str, endpoint: Endpoint) -> None:
        """
        Initialize the protocol of an endpoint.

        :param provider: The RAAT provider.
        :param protocol_id: The id of the protocol.
        :param endpoint: The endpoint as discovery found it.
        """
        super().__init__(provider, protocol_id)
        self.device = RaatDevice(endpoint, self.logger.getChild(protocol_id))
        self._attr_name = endpoint.name
        self._attr_supported_features = {
            PlayerFeature.PLAY_MEDIA,
            PlayerFeature.PAUSE,
            PlayerFeature.VOLUME_SET,
            PlayerFeature.VOLUME_MUTE,
            PlayerFeature.ENQUEUE,
        }
        self._stream: LocalStream | None = None
        self._stream_lock = asyncio.Lock()
        self._last_status = 0.0
        self._last_status_key: tuple[Any, ...] | None = None
        self._artwork_url: str | None = None
        # the endpoint as it was when it refused our script
        self._refused_endpoint: Endpoint | None = None
        self._unavailable_timer = f"raat_unavailable_{protocol_id}"
        self._unavailable = False
        self._remove_listener = self.device.add_listener(self._on_event)
        self.update_endpoint(endpoint)

    @property
    def uses_http_streaming(self) -> bool:
        """Return False: the audio goes over the RAAT connection."""
        return False

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the PCM formats the endpoint takes."""
        pairs = {(rate, bits) for rate, bits, channels in self.device.formats if channels == 2}
        return playable_formats_for((ContentType.UNKNOWN,), pairs or {DEFAULT_FORMAT[:2]})

    @property
    def declares_supported_sample_rates(self) -> bool:
        """Return True: the endpoint lists the formats it takes."""
        return True

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return the player queue and the continuous stream."""
        return {PlaybackMethod.PLAYER_QUEUE, PlaybackMethod.CONTINUOUS}

    def update_endpoint(self, endpoint: Endpoint) -> None:
        """
        Take what discovery found about the endpoint (again).

        :param endpoint: The endpoint.
        """
        self.device.endpoint = endpoint
        self._attr_device_info = DeviceInfo(model=endpoint.model, manufacturer=endpoint.vendor)
        self._attr_device_info.add_identifier(IdentifierType.IP_ADDRESS, endpoint.host)
        self._attr_device_info.add_identifier(IdentifierType.UUID, endpoint.unique_id)
        # an endpoint that refused our script stays unavailable until it changes, as with new firmware
        self._attr_available = endpoint != self._refused_endpoint and not self._unavailable

    def make_unavailable(self, seconds: float) -> None:
        """
        Make the protocol unavailable for a while; discovery leaves it so.

        Its player plays its Sendspin output over another protocol of the device meanwhile,
        and the protocol only comes back once its player does not play.

        :param seconds: How long it stays unavailable at least.
        """
        self._unavailable = True
        self._attr_available = False
        self.mass.call_later(seconds, self._end_unavailable, task_id=self._unavailable_timer)
        self.update_state()

    async def connect(self) -> None:
        """Connect to the endpoint when not connected, and read its volume."""
        if self.device.endpoint == self._refused_endpoint:
            return
        try:
            await self.device.connect()
        except ScriptRefusedError as err:
            if err.signed_only:
                self.logger.warning(
                    "%s only runs signed scripts, so RAAT is not available on it",
                    self.display_name,
                )
            else:
                self.logger.warning(
                    "Our script fails on %s, so RAAT is not available on it: %s",
                    self.display_name,
                    err,
                )
            self._refused_endpoint = self.device.endpoint
            self._attr_available = False
            self.update_state()
            return
        except (OSError, TimeoutError, LinkError) as err:
            self.logger.debug("Cannot connect to %s: %s", self.display_name, err)
            return
        self._update_volume(self.device.volume_state)
        self.update_state()

    async def on_attach(self, player: Player) -> None:
        """Connect to the endpoint once the protocol has its player, and bridge it to Sendspin."""
        self.mass.create_task(self.connect())
        provider = cast("RaatProvider", self.provider)
        self.mass.create_task(provider.bridge_manager.evaluate_bridge(self))

    async def on_detach(self) -> None:
        """Stop what plays and close the connection."""
        await super().on_detach()
        self.mass.cancel_timer(self._unavailable_timer)
        # an attach again starts afresh
        self._unavailable = False
        self.update_endpoint(self.device.endpoint)
        await self._stop_stream(teardown=True)
        await self.device.close()

    async def play_media(self, media: PlayerMedia) -> None:
        """Play media on the endpoint, and the items the queue hands over after it."""
        await self._ensure_connected()
        async with self._stream_lock:
            if self._stream is not None:
                await self._stream.stop()
                self._stream = None
            await self.device.claim(self, self._on_output_taken)
            stream = LocalStream(self.mass, self.device, media, self._get_audio, self._on_started)
            self._stream = stream
            self._attr_current_media = media
            self._attr_elapsed_time = 0
            self._attr_elapsed_time_last_updated = time.time()
            self._attr_playback_state = PlaybackState.PLAYING
            self._artwork_url = None
            stream.start()
            self.mass.create_task(self._watch(stream))
        self.update_state()

    async def enqueue_next_media(self, media: PlayerMedia) -> None:
        """Hand the next item of the queue to the stream that plays."""
        if self._stream is not None:
            self._stream.set_next(media)

    async def play(self) -> None:
        """Play on after a pause."""
        if (stream := self._stream) is None or not stream.paused:
            return
        await self._command(stream.resume())
        self._attr_playback_state = PlaybackState.PLAYING
        self.update_state()

    async def pause(self) -> None:
        """Hold the output where it plays."""
        if (stream := self._stream) is None:
            return
        await self._command(stream.pause())
        self._attr_playback_state = PlaybackState.PAUSED
        self._send_status(force=True)
        self.update_state()

    async def stop(self) -> None:
        """Stop playback and release the output."""
        await self._stop_stream(teardown=True)
        self.update_state()

    async def volume_set(self, volume_level: int) -> None:
        """Set the volume of the device."""
        await self._ensure_connected()
        if not (state := self.device.volume_state):
            raise PlayerCommandFailed(f"{self.display_name} reports no volume")
        value = to_device_volume(volume_level, state)
        await self._command(self.device.link.command(f"volume {value:g}", "volume_set"))
        self._attr_volume_level = volume_level
        self.update_state()

    async def volume_mute(self, muted: bool) -> None:  # noqa: FBT001 - the signature of the base
        """Mute or unmute the device."""
        await self._ensure_connected()
        await self._command(self.device.link.command(f"mute {int(muted)}", "mute_set"))
        self._attr_volume_muted = muted
        self.update_state()

    async def release_output(self) -> None:
        """Stop local playback, for a Sendspin bridge that takes the output over."""
        if self._stream is not None:
            await self._stop_stream(teardown=False)
            self.update_state()

    def show_artwork(self, media: PlayerMedia | None, *, force: bool = False) -> None:
        """
        Show the artwork of a media on the device.

        :param media: What plays.
        :param force: Also send it when the device shows it already.
        """
        if media is None or not media.image_url:
            return
        if force or media.image_url != self._artwork_url:
            self._artwork_url = media.image_url
            self.mass.create_task(self._send_artwork(media.image_url))

    def _end_unavailable(self) -> None:
        if self.player is not None and self.player.playback_state == PlaybackState.PLAYING:
            # coming back takes the Sendspin output over, which drops the player out of its group
            self.mass.call_later(
                UNAVAILABLE_RECHECK_SECONDS, self._end_unavailable, task_id=self._unavailable_timer
            )
            return
        self._unavailable = False
        self.update_endpoint(self.device.endpoint)
        self.update_state()

    async def _ensure_connected(self) -> None:
        if not self.device.connected:
            try:
                await self.device.connect()
            except (OSError, TimeoutError, LinkError) as err:
                raise PlayerCommandFailed(f"Cannot connect to {self.display_name}: {err}") from err

    async def _command(self, command: Any) -> Any:
        try:
            return await command
        except (LinkError, TimeoutError) as err:
            raise PlayerCommandFailed(f"{self.display_name}: {err}") from err

    def _get_audio(self, media: PlayerMedia, audio_format: AudioFormat) -> AsyncGenerator[bytes]:
        return self.mass.streams.get_stream(media, audio_format, self.protocol_id)

    async def _on_started(self) -> None:
        """Tell the device it plays, right before the output starts: it only routes audio then."""
        # the device shows its own artwork again after a setup of the output
        self._send_status(force=True, state="playing", force_artwork=True)

    async def _on_output_taken(self) -> None:
        await self._stop_stream(teardown=False)
        self.update_state()

    async def _stop_stream(self, *, teardown: bool, stream: LocalStream | None = None) -> None:
        """Stop what plays, or only `stream` when that is still what plays."""
        async with self._stream_lock:
            if stream is not None and self._stream is not stream:
                return
            stream, self._stream = self._stream, None
            if stream is not None:
                await stream.stop()
            self._attr_playback_state = PlaybackState.IDLE
            self._attr_current_media = None
            self.device.disown(self)
            if teardown and self.device.connected:
                with suppress(LinkError, TimeoutError):
                    self.device.link.send_status(status_message("stopped", None, 0))
                    await self.device.teardown()

    async def _watch(self, stream: LocalStream) -> None:
        """Report the end of a stream that played out or failed."""
        await stream.finished.wait()
        if self._stream is not stream:
            return
        if stream.error is not None:
            self.logger.warning("Playback on %s stopped: %s", self.display_name, stream.error)
        # a new stream can replace this one while the lock is awaited
        await self._stop_stream(teardown=True, stream=stream)
        self.update_state()

    def _on_event(self, event: dict[str, Any]) -> None:
        name = event.get("evt")
        if name == "stats":
            self._on_stats(int(event.get("play_head") or 0), playing=bool(event.get("playing")))
        elif name == "volume" and isinstance(state := event.get("state"), dict):
            self._update_volume(state)
            self.update_state()
        elif name == "control" and self.player is not None:
            if command := control_command(event.get("args")):
                self.logger.debug("%s asks for %s", self.display_name, command)
                self.mass.create_task(getattr(self.mass.players, command)(self.player.player_id))
            else:
                self.logger.info("Unknown control of %s: %s", self.display_name, event.get("args"))
        elif name == "disconnected" and self._stream is not None:
            self.logger.warning("Connection to %s lost while playing", self.display_name)

    def _on_stats(self, play_head: int, *, playing: bool) -> None:
        if (stream := self._stream) is None or self.device.owner is not self:
            return
        stream.on_stats(play_head, playing=playing)
        if (current := stream.current()) is None:
            return
        segment, elapsed = current
        changed = self._attr_current_media is not segment.media
        self._attr_current_media = segment.media
        self._attr_elapsed_time = elapsed
        self._attr_elapsed_time_last_updated = time.time()
        if not stream.paused:
            self._attr_playback_state = PlaybackState.PLAYING
        self._send_status(force=changed)
        self.update_state()

    def _update_volume(self, state: dict[str, Any] | None) -> None:
        if not state:
            return
        if (level := to_volume_level(state)) is not None:
            self._attr_volume_level = level
        if (muted := state.get("mute")) is not None:
            self._attr_volume_muted = bool(muted)

    def _send_status(
        self, *, force: bool = False, state: str | None = None, force_artwork: bool = False
    ) -> None:
        """Send the transport status: what plays and where, at most once a second unless forced."""
        if not self.device.connected or (stream := self._stream) is None:
            return
        if state is None:
            state = "paused" if stream.paused else "playing"
        current = stream.current()
        media = current[0].media if current else stream.upcoming
        elapsed = current[1] if current else 0.0
        now = time.monotonic()
        key = (state, id(media))
        if not force and key == self._last_status_key and now - self._last_status < STATUS_INTERVAL:
            return
        self._last_status, self._last_status_key = now, key
        self.device.link.send_status(status_message(state, media, elapsed))
        self.show_artwork(media, force=force_artwork)

    async def _send_artwork(self, url: str) -> None:
        try:
            image = await self.mass.metadata.get_thumbnail(
                url, provider="builtin", size=ARTWORK_SIZE, image_format="jpeg"
            )
        except Exception as err:  # noqa: BLE001 - artwork is a nicety, never a failure
            self.logger.debug("No artwork for %s: %s", url, err)
            return
        if isinstance(image, bytes) and self.device.connected and self._artwork_url == url:
            self.device.link.send_artwork("image/jpeg", image)
