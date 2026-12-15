"""
Playback of a queue on one RAAT endpoint: the audio of each item pushed ahead of the play head.

Items in one format follow each other in one stream of the output, so they play gapless. An
item in another format waits until the audio before it played out and sets the output up
again in its own format.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.errors import MusicAssistantError
from music_assistant_models.media_items import AudioFormat

from .device import PcmFormat, RaatDevice, choose_format

if TYPE_CHECKING:
    from music_assistant_models.player import PlayerMedia

    from music_assistant.mass import MusicAssistant

# how far the audio sent runs ahead of the play head
LEAD_SECONDS = 3.0
# the audio the output holds before it starts
PREFILL_SECONDS = 1.0
CHUNK_FRAMES = 4096
# the format of audio whose format is not known up front, such as a radio station
UNKNOWN_SOURCE_FORMAT = (44100, 16)

type AudioSource = Callable[[PlayerMedia, AudioFormat], AsyncGenerator[bytes]]


@dataclass
class Segment:
    """An item in the stream of the output: the stream sample its first frame is written at."""

    start: int
    media: PlayerMedia
    sample_rate: int
    # one past the last frame, once the audio of the item is all written
    end: int | None = None


class LocalStream:
    """Feeds media to a RAAT endpoint, and the next item the queue hands over after each one."""

    def __init__(
        self,
        mass: MusicAssistant,
        device: RaatDevice,
        media: PlayerMedia,
        get_audio: AudioSource,
        on_started: Callable[[], Awaitable[None]],
    ) -> None:
        """
        Initialize; nothing plays before `start`.

        :param mass: The Music Assistant instance.
        :param device: The endpoint to play on.
        :param media: The media to play first.
        :param get_audio: Returns the PCM audio of a media in a format.
        :param on_started: Awaited right before the output starts, such as to send a status.
        """
        self.mass = mass
        self.device = device
        self.segments: list[Segment] = []
        self.play_head = 0
        self.write_head = 0
        self.playing = False
        self.paused = False
        self.finished = asyncio.Event()
        # the media the output is prepared for, before its audio is written
        self.upcoming: PlayerMedia | None = media
        self.error: Exception | None = None
        self._first: PlayerMedia | None = media
        self._next: PlayerMedia | None = None
        self._get_audio = get_audio
        self._on_started = on_started
        self._format: PcmFormat | None = None
        self._started = False
        self._progress = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def pcm_format(self) -> PcmFormat | None:
        """Return the format the output plays in."""
        return self._format

    def start(self) -> None:
        """Start feeding the output."""
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Stop feeding the output; the output keeps what it holds."""
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        self.finished.set()

    def set_next(self, media: PlayerMedia) -> None:
        """
        Hand over the item to play after the one that is fed now.

        :param media: The next item.
        """
        self._next = media
        self._progress.set()

    def on_stats(self, play_head: int, *, playing: bool) -> None:
        """
        Take a play head the output reports.

        :param play_head: The stream sample the output plays now.
        :param playing: Whether the output plays.
        """
        self.play_head = play_head
        self.playing = playing
        self._progress.set()

    def current(self) -> tuple[Segment, float] | None:
        """Return the segment the play head is in, with the seconds played of it."""
        segment = next(
            (s for s in reversed(self.segments) if s.start <= self.play_head),
            self.segments[0] if self.segments else None,
        )
        if segment is None:
            return None
        frames = max(0, self.play_head - segment.start)
        if segment.end is not None:
            frames = min(frames, segment.end - segment.start)
        return segment, frames / segment.sample_rate

    async def pause(self) -> None:
        """Hold the output; it keeps its stream."""
        self.paused = True
        await self.device.link.command("pause", "paused")

    async def resume(self) -> None:
        """Play on from where the output was held."""
        self.paused = False
        await self._on_started()
        await self.device.start()

    async def _run(self) -> None:
        media = self._first
        self._first = None
        first = True
        try:
            while media is not None:
                self.upcoming = media
                pcm_format = await self._format_for(media)
                if first or pcm_format != self._format:
                    await self._prepare_output(pcm_format, first=first)
                first = False
                await self._feed(media, pcm_format)
                media = await self._wait_for_next()
            await self._play_out()
        except Exception as err:  # noqa: BLE001 - reported by the player, whatever failed
            self.error = err
        finally:
            self.finished.set()

    async def _format_for(self, media: PlayerMedia) -> PcmFormat:
        """Return the output format for a media: its own format, as far as the output takes it."""
        rate, bits = UNKNOWN_SOURCE_FORMAT
        if (
            media.source_id
            and media.queue_item_id
            and media.media_type != MediaType.FLOW_STREAM
            and (item := self.mass.player_queues.get_item(media.source_id, media.queue_item_id))
        ):
            if item.streamdetails is None:
                with suppress(MusicAssistantError):
                    await self.mass.streams.audio.get_stream_details(queue_item=item)
            if item.streamdetails is not None:
                audio_format = item.streamdetails.audio_format
                rate = audio_format.sample_rate or rate
                bits = audio_format.bit_depth or bits
        return choose_format(self.device.formats, rate, bits)

    async def _prepare_output(self, pcm_format: PcmFormat, *, first: bool) -> None:
        """Get the output ready for audio in a format, on an empty stream."""
        if first and self.device.output == pcm_format:
            # the output plays on in its format: only what it still holds goes
            reply = await self.device.link.command("flush", "flushed")
            base = int(reply.get("sample") or 0)
        else:
            if not first:
                # the audio in the previous format plays out first
                await self._play_out()
            if (wait := self.device.input_switch_seconds) > 0:
                await self.device.select_source()
            await self.device.setup(pcm_format)
            if wait > 0:
                # some devices crash on a status before the setup of their output
                await self._on_started()
                self.device.mark_active()
                await asyncio.sleep(wait)
            base = 0
        self._format = pcm_format
        self.segments.clear()
        self.write_head = self.play_head = base
        self._started = False

    async def _feed(self, media: PlayerMedia, pcm_format: PcmFormat) -> None:
        """Write the audio of a media into the stream of the output."""
        segment = Segment(self.write_head, media, pcm_format.sample_rate)
        self.segments.append(segment)
        audio_format = AudioFormat(
            content_type=ContentType.from_bit_depth(pcm_format.bit_depth),
            sample_rate=pcm_format.sample_rate,
            bit_depth=pcm_format.bit_depth,
            channels=pcm_format.channels,
        )
        chunk_bytes = CHUNK_FRAMES * pcm_format.frame_bytes
        prefill = int(PREFILL_SECONDS * pcm_format.sample_rate)
        pending = b""
        async for data in self._get_audio(media, audio_format):
            pending += data
            usable = len(pending) - len(pending) % pcm_format.frame_bytes
            for offset in range(0, usable, chunk_bytes):
                await self._write(pending[offset : min(offset + chunk_bytes, usable)])
                if not self._started and self.write_head - segment.start >= prefill:
                    await self._start(segment.start)
            pending = pending[usable:]
        segment.end = self.write_head
        if not self._started and self.write_head > segment.start:
            await self._start(segment.start)

    async def _write(self, pcm: bytes) -> None:
        """Write audio at the write head, once the play head is close enough."""
        assert self._format is not None
        lead = int(LEAD_SECONDS * self._format.sample_rate)
        while self._started and self.write_head - self.play_head > lead:
            await self._wait_for_progress()
        self.device.link.send_audio(self.write_head, pcm)
        self.write_head += len(pcm) // self._format.frame_bytes
        await self.device.link.drain()

    async def _start(self, sample: int) -> None:
        await self._on_started()
        await self.device.start(sample)
        self.device.mark_active()
        self._started = True

    async def _wait_for_next(self) -> PlayerMedia | None:
        """Return the next item once the queue hands it over, None once all audio played."""
        while self._next is None and self.play_head < self.write_head:
            await self._wait_for_progress()
        media, self._next = self._next, None
        return media

    async def _play_out(self) -> None:
        """Wait until the output played all audio it was sent."""
        while self._started and self.play_head < self.write_head:
            await self._wait_for_progress()

    async def _wait_for_progress(self) -> None:
        self._progress.clear()
        with suppress(TimeoutError):
            await asyncio.wait_for(self._progress.wait(), 1.0)
        if self.device.output is None:
            raise ConnectionError(f"{self.device.endpoint.name} lost its output")
