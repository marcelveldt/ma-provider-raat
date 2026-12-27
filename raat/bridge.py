"""
Sendspin bridge for RAAT: lets a RAAT endpoint play in a Sendspin group.

The bridge registers the endpoint as an external Sendspin client. Sendspin stamps every chunk
with the server-clock time it is due at; the bridge maps that time onto the clock of the
output, which it samples while it plays, and writes the chunk at the stream sample that plays
then. The output plays its stream on its own clock, so the drift between the two clocks is
absorbed by the placement: now and then a frame is repeated or dropped.

The output plays one fixed format, which Sendspin converts the audio of the group to.

Audio flow:
Sendspin PushStream -> BridgePlayerRole.on_audio_chunk -> placement -> RAAT stream of the output
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from contextlib import suppress
from typing import TYPE_CHECKING, Any, ClassVar, cast

import numpy as np
from aiosendspin.models.core import ClientHelloPayload
from aiosendspin.models.core import DeviceInfo as SendspinDeviceInfo
from aiosendspin.models.player import ClientHelloPlayerSupport, SupportedAudioFormat
from aiosendspin.models.types import AudioCodec, PlayerCommand
from music_assistant_models.enums import IdentifierType

from music_assistant.helpers.util import is_valid_mac_address
from music_assistant.providers.sendspin.bridge_manager import SendspinBridgeManagerBase
from music_assistant.providers.sendspin.bridge_role import BRIDGE_ROLE_ID, BridgePlayerRole
from music_assistant.providers.sendspin.helpers import (
    bridge_client_id_from_mac,
    bridge_client_id_from_uuid,
    holds_bridge_client,
)

from .clock import ChunkPlacer, ClockMapping, ClockSample, Timeline
from .device import PcmFormat
from .link import LinkError
from .player import RaatPlayer, status_message

if TYPE_CHECKING:
    from aiosendspin.server import ExternalStreamStartRequest, SendspinClient, SendspinServer
    from aiosendspin.server.roles import AudioChunk
    from music_assistant_models.player import PlayerMedia

    from music_assistant.models.player_protocol import PlayerProtocol
    from music_assistant.providers.sendspin.provider import SendspinProvider

    from .provider import RaatProvider

# the formats a bridge asks Sendspin for, best first, as far as the endpoint takes them
BRIDGE_FORMATS = ((44100, 24), (48000, 24), (44100, 16), (48000, 16))
# how far ahead of its time Sendspin delivers the first chunk: with a set up output, the
# output delay plus WARM_LEAD_MARGIN_MS; else the setup, clock readings and output delay
# take SETUP_START_LEAD_MS, plus the input switch on a device that was quiet for a while;
# once the output plays, the output delay plus WARM_LEAD_MARGIN_MS again
SETUP_START_LEAD_MS = 2000
COLD_START_LEAD_MS = 6500
# how far ahead of its time a stream that plays is delivered at least, which is what a live
# source is heard later by, on all players of the group: the output delay plus
# WARM_LEAD_MARGIN_MS, or this while the output delay is not known yet
MIN_BUFFER_MS = 1000
# how far ahead of now audio is written: devices choke on large bursts
WRITE_AHEAD_NS = 3_000_000_000
# the time a start gets on top of the output delay of the device
START_MARGIN_NS = 50_000_000
# a warm start or a clear of audio ahead must be this much further ahead than the output delay
WARM_LEAD_MARGIN_MS = 300
# clock readings: quickly after a setup, then once a second
CLOCK_FAST_READINGS = 5
CLOCK_FAST_INTERVAL = 0.1
CLOCK_INTERVAL = 1.0
CLOCK_TIMEOUT = 2.0
# seconds the output stays set up after a stream ended, for the stream that follows
WARM_GRACE_SECONDS = 4.0
# the most silence written over audio that a clear dropped
MAX_SILENCE_SECONDS = 20
STATUS_INTERVAL = 5.0
# failures in a row to get the output ready after which the bridge gives the device up, and
# the seconds RAAT is then unavailable on it, so another bridge of the device takes over
MAX_FAILURES = 3
GIVE_UP_SECONDS = 600.0


def bridge_format(supported: list[tuple[int, int, int]]) -> PcmFormat:
    """
    Return the format a bridge plays in.

    :param supported: The (sample rate, bit depth, channels) the endpoint takes.
    """
    stereo = {(rate, bits) for rate, bits, channels in supported if channels == 2}
    for rate, bits in BRIDGE_FORMATS:
        if not stereo or (rate, bits) in stereo:
            return PcmFormat(rate, bits)
    rate, bits = min(stereo)
    return PcmFormat(rate, bits)


def media_elapsed(media: PlayerMedia) -> float | None:
    """
    Return how far a media has played now, in seconds, when the media reports it.

    :param media: What a player plays.
    """
    if media.elapsed_time is None:
        return None
    if media.elapsed_time_last_updated is None:
        return media.elapsed_time
    return media.elapsed_time + max(0.0, time.time() - media.elapsed_time_last_updated)


def packed_pcm(data: bytes, bit_depth: int) -> bytes:
    """
    Return Sendspin bridge audio as packed little-endian PCM.

    :param data: Audio as the bridge role delivers it: 24-bit samples in 32-bit containers.
    :param bit_depth: The bit depth of the audio.
    """
    if bit_depth != 24:
        return data
    return np.frombuffer(data, dtype=np.uint8).reshape(-1, 4)[:, 1:].tobytes()


class SendspinRaatBridge:
    """The Sendspin bridge of one RAAT endpoint."""

    def __init__(
        self, provider: RaatProvider, protocol: RaatPlayer, sendspin_server: SendspinServer
    ) -> None:
        """
        Initialize the bridge; nothing registers before `start`.

        :param provider: The RAAT provider.
        :param protocol: The protocol of the endpoint.
        :param sendspin_server: The Sendspin server to register with.
        """
        self.provider = provider
        self.mass = provider.mass
        self.protocol = protocol
        self.device = protocol.device
        self.sendspin_server = sendspin_server
        self.logger = provider.logger.getChild(f"bridge.{protocol.protocol_id}")
        self.format = PcmFormat(*BRIDGE_FORMATS[0])
        self.clock = ClockMapping()
        self._client: SendspinClient | None = None
        self._client_id: str | None = None
        self._role: BridgePlayerRole | None = None
        self._streaming = False
        self._ready = False
        self._pending: deque[AudioChunk] = deque()
        self._wake = asyncio.Event()
        self._needs_flush = False
        self._clear_from_us: int | None = None
        self._placer: ChunkPlacer | None = None
        # the stream sample the next start of the output plays first
        self._base_sample = 0
        self._clock_task: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._teardown_timer = f"raat_bridge_teardown_{protocol.protocol_id}"
        # the uri of the media the device shows
        self._shown_uri: str | None = None
        self._remove_listener = self.device.add_listener(self._on_device_event)

    @property
    def is_registered(self) -> bool:
        """Return whether the bridge is registered with Sendspin."""
        return self._client is not None

    async def start(self) -> None:
        """Register the endpoint as an external Sendspin client."""
        manager = self.provider.bridge_manager
        if not (client_id := manager.bridge_client_id(self.protocol)):
            return
        with suppress(OSError, TimeoutError, LinkError):
            await self.device.connect()
        self.format = bridge_format(self.device.formats)
        endpoint = self.device.endpoint
        hello = ClientHelloPayload(
            client_id=client_id,
            name=f"{self.protocol.display_name} (RAAT)",
            version=1,
            # player@v1 is never used for a bridge, aiosendspin needs it to read player_support
            supported_roles=[BRIDGE_ROLE_ID, "player@v1"],
            device_info=SendspinDeviceInfo(
                product_name=endpoint.model, manufacturer=endpoint.vendor
            ),
            player_support=ClientHelloPlayerSupport(
                supported_formats=[
                    SupportedAudioFormat(
                        codec=AudioCodec.PCM,
                        channels=self.format.channels,
                        sample_rate=self.format.sample_rate,
                        bit_depth=self.format.bit_depth,
                    )
                ],
                buffer_capacity=1_000_000,
                supported_commands=[PlayerCommand.VOLUME, PlayerCommand.MUTE],
            ),
        )
        if sendspin := cast("SendspinProvider | None", self.mass.get_provider("sendspin")):
            sendspin.register_bridge_identifiers(
                client_id, {IdentifierType.UUID: endpoint.unique_id}
            )
            sendspin.register_bridge_underlying_protocol(client_id, self.protocol.protocol_id)
        self._client_id = client_id
        self._client = self.sendspin_server.register_external_player(
            hello, on_stream_start=self._on_stream_start
        )
        if roles := self._client.roles_by_family("player"):
            self._role = cast("BridgePlayerRole", roles[0])
            self._role.set_callbacks(
                on_audio_chunk=self._on_audio_chunk,
                on_volume_change=self._on_volume_change,
                on_mute_change=self._on_mute_change,
                on_stream_start=self._on_role_stream_start,
                on_stream_end=self._on_stream_end,
                on_stream_clear=self._on_stream_clear,
                on_explicit_stop=self._on_explicit_stop,
                initial_volume=self.protocol.volume_level or 25,
                initial_muted=bool(self.protocol.volume_muted),
            )
            self._role.take_timed_clears(self._on_stream_clear_from, self._warm_lead_ms)
            self._role.setup_audio_requirements(
                self.format.sample_rate, self.format.bit_depth, self.format.channels
            )
            self._set_lead(COLD_START_LEAD_MS)
        self.logger.info(
            "Sendspin bridge registered for %s (client_id=%s, %s)",
            self.protocol.display_name,
            client_id,
            self.format,
        )

    async def stop(self) -> None:
        """Stop streaming and unregister the bridge."""
        self._remove_listener()
        if self._halt():
            await self._release_output()
        if self._client is not None and self._client_id is not None:
            if holds_bridge_client(self.mass, self._client_id, self.protocol.protocol_id):
                await self.sendspin_server.remove_client(self._client_id)
            self._client = None
            self._role = None

    def _on_stream_start(self, request: ExternalStreamStartRequest) -> None:
        """Get the output ready for a stream Sendspin starts."""
        self.mass.cancel_timer(self._teardown_timer)
        if self._ready and self.device.output == self.format and self.device.connected:
            lead_ms = self._warm_lead_ms()
        elif self.device.input_switch_seconds == 0:
            lead_ms = SETUP_START_LEAD_MS
        else:
            lead_ms = COLD_START_LEAD_MS
        self._set_lead(lead_ms)
        self._pending.clear()
        if self._streaming:
            self._needs_flush = True
            self._wake.set()
            return
        self._streaming = True
        self._run(self._stream())

    def _on_role_stream_start(self) -> None:
        """Start the placement over for the stream that starts."""
        if self._placer is not None:
            self._needs_flush = True
            self._wake.set()

    def _on_audio_chunk(self, chunk: AudioChunk) -> None:
        if not self._streaming:
            return
        self._pending.append(chunk)
        self._wake.set()

    def _on_stream_clear(self) -> None:
        """Drop all audio: Sendspin delivers other audio from now on."""
        self._pending.clear()
        self._needs_flush = True
        self._wake.set()

    def _on_stream_clear_from(self, from_us: int) -> None:
        """
        Drop the audio from a time on, which Sendspin delivers again with other audio.

        :param from_us: The server-clock time the audio comes again from.
        """
        self._pending = deque(chunk for chunk in self._pending if chunk.timestamp_us < from_us)
        self._clear_from_us = from_us
        self._wake.set()

    def _warm_lead_ms(self) -> int:
        return self.device.output_delay_ns // 1_000_000 + WARM_LEAD_MARGIN_MS

    def _set_lead(self, lead_ms: int) -> None:
        """Ask Sendspin to deliver audio this far ahead of its time, in ms."""
        if self._role is not None:
            min_buffer_ms = self._warm_lead_ms() if self.device.output_delay_ns else MIN_BUFFER_MS
            self._role.set_timing(required_lead_time_ms=lead_ms, min_buffer_ms=min_buffer_ms)

    def _on_stream_end(self) -> None:
        """Let the output play out what it holds, and release it some time after."""
        if not self._streaming:
            return
        delay = WARM_GRACE_SECONDS
        if self._placer is not None and self._placer.next_sample is not None:
            end_ns = self._placer.timeline.device_ns_of(self._placer.next_sample)
            end_us = self.clock.to_server_us(end_ns)
            delay += max(0.0, (end_us - self.sendspin_server.clock.now_us()) / 1e6)
        self.mass.call_later(delay, self._release_after_end, task_id=self._teardown_timer)

    def _on_explicit_stop(self) -> None:
        """Stop the output at once for a stop the user asked for."""
        self.mass.cancel_timer(self._teardown_timer)
        if self._halt():
            self._run(self._release_output())

    def _on_volume_change(self, volume: int) -> None:
        self.mass.create_task(self.protocol.volume_set(volume))

    def _on_mute_change(self, muted: bool) -> None:  # noqa: FBT001 - a callback of the role
        self.mass.create_task(self.protocol.volume_mute(muted))

    def _on_device_event(self, event: dict[str, Any]) -> None:
        name = event.get("evt")
        if name == "volume" and self._role is not None:
            self._role.update_player_state(
                volume=self.protocol.volume_level, muted=self.protocol.volume_muted
            )
        elif name in ("output_lost", "disconnected") and self._streaming:
            self._ready = False
            self._wake.set()

    def _release_after_end(self) -> None:
        if not self._pending and self._halt():
            self._run(self._release_output())

    async def _on_output_taken(self) -> None:
        """Stop streaming: local playback took the output."""
        self._halt()

    def _halt(self) -> bool:
        """
        Stop writing audio and reading the clock.

        :return: Whether the bridge streamed.
        """
        was_streaming = self._streaming
        self._streaming = self._ready = False
        self._pending.clear()
        self._placer = None
        self._wake.set()
        for task in list(self._tasks):
            task.cancel()
        return was_streaming

    async def _release_output(self) -> None:
        """Stop the output and give it up, when the bridge still has it."""
        if self.device.owner is not self:
            return
        self.device.disown(self)
        if self.device.connected:
            with suppress(LinkError, TimeoutError):
                self.device.link.send_status(status_message("stopped", None, 0))
                await self.device.teardown()

    async def _stream(self) -> None:
        """Get the output ready, then write the audio Sendspin delivers while the stream lasts."""
        await self.device.claim(self, self._on_output_taken)
        failures = 0
        while self._streaming:
            try:
                if not self._ready:
                    await self._prepare()
                await self._write_pending()
            except (OSError, TimeoutError, LinkError) as err:
                failures += 1
                if failures >= MAX_FAILURES:
                    self._give_up(err)
                    return
                self.logger.warning("Bridge of %s failed: %s", self.protocol.display_name, err)
                self._ready = False
                self._placer = None
                await asyncio.sleep(1)
                continue
            failures = 0
            self._wake.clear()
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), 0.5)

    def _give_up(self, err: Exception) -> None:
        """Stop streaming; RAAT is unavailable for a while when another protocol of the device can play."""
        takes_over = self.provider.bridge_manager.has_other_carrier(self.protocol)
        self.logger.warning(
            "Bridge of %s failed %d times in a row, %s: %s",
            self.protocol.display_name,
            MAX_FAILURES,
            f"RAAT is unavailable on it for {GIVE_UP_SECONDS / 60:.0f} minutes"
            if takes_over
            else "the next play tries again",
            err,
        )
        self._halt()
        # run apart from the stream task, which the halt cancels
        self._run(self._release_output())
        if takes_over:
            self.protocol.make_unavailable(GIVE_UP_SECONDS)

    async def _prepare(self) -> None:
        """Set the output up in the bridge format and fit its clock."""
        self._placer = None
        await self.device.connect()
        if (wait := self.device.input_switch_seconds) > 0:
            await self.device.select_source()
        if self.device.output != self.format:
            await self.device.setup(self.format)
            self._base_sample = 0
        else:
            await self._flush()
        if wait > 0:
            # some devices crash on a status before the setup of their output
            self._send_status()
            await asyncio.sleep(wait)
            self.device.mark_active()
        # some devices start their clock again with a setup
        self.clock.reset()
        self._needs_flush = False
        self._send_status(force_artwork=True)
        for _ in range(CLOCK_FAST_READINGS):
            await self._read_clock()
            await asyncio.sleep(CLOCK_FAST_INTERVAL)
        self.logger.debug(
            "Output of %s ready in %s, %d clock readings, delay %.0f ms",
            self.protocol.display_name,
            self.format,
            self.clock.count,
            self.device.output_delay_ns / 1e6,
        )
        self._ready = True
        if self._clock_task is not None:
            self._clock_task.cancel()
        self._clock_task = self._run(self._clock_loop())

    async def _flush(self) -> None:
        """Stop the output and drop what its stream holds; the next start goes on after it."""
        reply = await self.device.link.command("flush", "flushed")
        self._base_sample = int(reply.get("sample") or 0)
        self._placer = None

    async def _write_pending(self) -> None:
        """Write the chunks that arrived, starting the output on the first one still in time."""
        link = self.device.link
        if self._needs_flush and self._placer is not None:
            await self._flush()
        self._needs_flush = False
        if (from_us := self._clear_from_us) is not None:
            self._clear_from_us = None
            self._silence_from(from_us)
        if not self.clock.ready or self.device.output != self.format:
            self.logger.debug(
                "Output of %s not ready: clock %s, output %s",
                self.protocol.display_name,
                self.clock.ready,
                self.device.output,
            )
            self._ready = False
            return
        now_ns = self.clock.to_device_ns(self.sendspin_server.clock.now_us())
        late = 0
        while self._pending and self._streaming:
            chunk = self._pending[0]
            due_ns = self.clock.to_device_ns(chunk.timestamp_us)
            if self._placer is not None and due_ns > now_ns + WRITE_AHEAD_NS:
                # the rest waits its turn
                break
            self._pending.popleft()
            if self._placer is None:
                if due_ns < now_ns + self.device.output_delay_ns + START_MARGIN_NS:
                    # too late to start the output with
                    late += 1
                    continue
                timeline = Timeline(self._base_sample, due_ns, self.format.sample_rate)
                self._placer = ChunkPlacer(timeline, self.format.frame_bytes)
                sample, data = self._placer.place(
                    due_ns, packed_pcm(chunk.data, self.format.bit_depth)
                )
                link.send_audio(sample, data)
                await self.device.start(timeline.sample, timeline.device_ns)
                self.device.mark_active()
                # a lower lead only brings the chunks to come closer to now; a higher one
                # would move the timeline of the whole group, so it waits for the next stream
                self._set_lead(self._warm_lead_ms())
                self.logger.debug(
                    "Started %s %.0f ms ahead", self.protocol.display_name, (due_ns - now_ns) / 1e6
                )
                continue
            sample, data = self._placer.place(due_ns, packed_pcm(chunk.data, self.format.bit_depth))
            link.send_audio(sample, data)
        if late:
            self.logger.debug(
                "Dropped %d chunks of %s that came too late to start with",
                late,
                self.protocol.display_name,
            )
        await link.drain()

    def _silence_from(self, from_us: int) -> None:
        """Write silence over the audio from a time on, which Sendspin delivers again."""
        if (placer := self._placer) is None or placer.next_sample is None:
            return
        start = placer.timeline.sample_at(self.clock.to_device_ns(from_us))
        frames = min(placer.next_sample - start, MAX_SILENCE_SECONDS * self.format.sample_rate)
        if frames <= 0:
            return
        silence = bytes(4096 * self.format.frame_bytes)
        for offset in range(0, frames, 4096):
            count = min(4096, frames - offset)
            self.device.link.send_audio(start + offset, silence[: count * self.format.frame_bytes])
        placer.next_sample = start

    async def _clock_loop(self) -> None:
        """Read the clock of the output while the bridge streams."""
        status_due = 0.0
        while True:
            await asyncio.sleep(CLOCK_INTERVAL)
            if not (self._streaming and self._ready):
                # the output can go during the sleep; a session without one has no clock to read
                break
            with suppress(TimeoutError, LinkError):
                await self._read_clock()
            status_due += CLOCK_INTERVAL
            if status_due >= STATUS_INTERVAL or self._current_uri() != self._shown_uri:
                status_due = 0.0
                self._send_status()

    async def _read_clock(self) -> None:
        clock = self.sendspin_server.clock
        sent_us = clock.now_us()
        reply = await self.device.link.command("clock 0", "clock", CLOCK_TIMEOUT)
        received_us = clock.now_us()
        if (device_ns := reply.get("local_time")) is not None:
            self.clock.add(ClockSample(sent_us, received_us, int(device_ns)))

    def _send_status(self, *, force_artwork: bool = False) -> None:
        """Show what the group plays on the device."""
        if not self.device.connected:
            return
        player = self.protocol.player
        media = player.current_media if player is not None else None
        # the elapsed time of a group player can run on over all the media it played
        elapsed = media_elapsed(media) if media is not None else None
        if elapsed is None:
            elapsed = (player.corrected_elapsed_time or 0.0) if player is not None else 0.0
        self.device.link.send_status(status_message("playing", media, elapsed))
        self._shown_uri = media.uri if media is not None else None
        self.protocol.show_artwork(media, force=force_artwork)

    def _current_uri(self) -> str | None:
        player = self.protocol.player
        media = player.current_media if player is not None else None
        return media.uri if media is not None else None

    def _run(self, coro: Any) -> asyncio.Task[None]:
        task: asyncio.Task[None] = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task


class RaatBridgeManager(SendspinBridgeManagerBase[SendspinRaatBridge]):
    """Manages the Sendspin bridges of the RAAT endpoints."""

    # before Squeezelite (10), AirPlay (20) and Chromecast (30): the endpoint places every
    # sample on its own clock and plays the audio as it is, so it carries the Sendspin output
    # of a device that also has those
    bridge_priority: ClassVar[int] = 5

    def qualifies(self, protocol: PlayerProtocol) -> bool:
        """Return True for every RAAT endpoint that is available."""
        return isinstance(protocol, RaatPlayer) and protocol.available

    def has_other_carrier(self, protocol: PlayerProtocol) -> bool:
        """
        Return whether another protocol of the player of a protocol can carry its Sendspin output.

        :param protocol: The protocol, which is attached to its player.
        """
        if (player := protocol.player) is None:
            return False
        return any(
            isinstance(
                manager := getattr(other.provider, "bridge_manager", None),
                SendspinBridgeManagerBase,
            )
            and other.available_for_playback
            and manager.qualifies(other)
            and self.mass.config.is_protocol_switched_on(other.protocol_id)
            for other in player.attached_protocols.values()
            if other is not protocol
        )

    def _own_client_id(self, protocol: PlayerProtocol) -> str | None:
        """Return the client id of the MAC address of the device, else of its endpoint id."""
        macs = sorted(
            value
            for kind, value in protocol.identifiers
            if kind == IdentifierType.MAC_ADDRESS and is_valid_mac_address(value)
        )
        if macs:
            return bridge_client_id_from_mac(macs[0])
        if isinstance(protocol, RaatPlayer):
            return bridge_client_id_from_uuid(protocol.device.endpoint.unique_id)
        return None

    def _create_bridge(self, protocol: PlayerProtocol) -> SendspinRaatBridge:
        sendspin_server = self.sendspin_server
        assert sendspin_server is not None  # guaranteed by _lifecycle_allows_bridge
        return SendspinRaatBridge(
            cast("RaatProvider", self.provider), cast("RaatPlayer", protocol), sendspin_server
        )
