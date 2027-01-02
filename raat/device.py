"""A RAAT endpoint as the provider holds it: its connection, its output and who uses that."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .link import EventCallback, LinkError, RaatLink
from .sood import Endpoint

# the format an endpoint gets when it lists none
DEFAULT_FORMAT = (44100, 16, 2)
SETUP_TIMEOUT = 15.0
SOURCE_TIMEOUT = 15.0
# an output that played this recently still has the input of the device; after a longer
# pause a device such as an AV receiver switches its input to RAAT only some seconds after a
# playing status
INPUT_KEPT_SECONDS = 30.0
INPUT_SWITCH_SECONDS = 5.0


@dataclass(frozen=True)
class PcmFormat:
    """The PCM format of an output."""

    sample_rate: int
    bit_depth: int
    channels: int = 2

    @property
    def frame_bytes(self) -> int:
        """Return the bytes of one frame."""
        return self.channels * self.bit_depth // 8


def choose_format(
    supported: list[tuple[int, int, int]], sample_rate: int, bit_depth: int
) -> PcmFormat:
    """
    Return the stereo format of an endpoint that comes closest to the format of the audio.

    The sample rate of the audio when the endpoint takes it, else the nearest one above it,
    else the highest one; then the bit depth of the audio, else the nearest one above it, else
    the highest one.

    :param supported: The (sample rate, bit depth, channels) the endpoint takes.
    :param sample_rate: The sample rate of the audio.
    :param bit_depth: The bit depth of the audio.
    """
    stereo = [(rate, bits) for rate, bits, channels in supported if channels == 2]
    if not stereo:
        return PcmFormat(*DEFAULT_FORMAT)
    rates = sorted({rate for rate, _ in stereo})
    rate = next((r for r in rates if r >= sample_rate), rates[-1])
    depths = sorted({bits for r, bits in stereo if r == rate})
    bits = next((b for b in depths if b >= bit_depth), depths[-1])
    return PcmFormat(rate, bits)


class RaatDevice:
    """
    The connection to one RAAT endpoint, shared by the player and its Sendspin bridge.

    One user of the output at a time: who claims it takes it from the one before.
    """

    def __init__(self, endpoint: Endpoint, logger: logging.Logger) -> None:
        """
        Initialize; nothing connects before `connect`.

        :param endpoint: The endpoint as discovery found it.
        :param logger: The logger to log to.
        """
        self.endpoint = endpoint
        self.logger = logger
        self.formats: list[tuple[int, int, int]] = []
        self.volume_state: dict[str, Any] | None = None
        # the format the output is set up in, with its output delay in ns
        self.output: PcmFormat | None = None
        self.output_delay_ns = 0
        self._link: RaatLink | None = None
        self._connect_lock = asyncio.Lock()
        self._listeners: list[EventCallback] = []
        self._owner: object | None = None
        self._release: Callable[[], Awaitable[None]] | None = None
        self._last_active = 0.0
        self._close_task: asyncio.Task[None] | None = None

    @property
    def connected(self) -> bool:
        """Return whether the endpoint is connected."""
        return self._link is not None and self._link.connected

    @property
    def link(self) -> RaatLink:
        """Return the open connection."""
        if self._link is None or not self._link.connected:
            raise LinkError(f"{self.endpoint.name} is not connected")
        return self._link

    @property
    def owner(self) -> object | None:
        """Return who uses the output now."""
        return self._owner

    @property
    def input_switch_seconds(self) -> float:
        """Return how long a playing status takes to give the output the input of the device."""
        if time.monotonic() - self._last_active < INPUT_KEPT_SECONDS:
            return 0.0
        return INPUT_SWITCH_SECONDS

    def add_listener(self, listener: EventCallback) -> Callable[[], None]:
        """
        Call a function for every event of the endpoint.

        :param listener: The function.
        :return: A function that removes it again.
        """
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener) if listener in self._listeners else None

    async def connect(self) -> None:
        """Connect when not connected, and read what the endpoint takes."""
        async with self._connect_lock:
            if self.connected:
                return
            link = RaatLink(self.endpoint.host, self.endpoint.port, self._on_event, self.logger)
            loaded = await link.connect()
            self._link = link
            self.output = None
            if isinstance(volume := loaded.get("volume"), dict):
                self.volume_state = volume
            try:
                reply = await link.command("formats", "formats")
                self.formats = [
                    (int(rate), int(bits), int(channels))
                    for rate, bits, channels in reply.get("list") or []
                ]
            except (LinkError, TimeoutError, ValueError, TypeError) as err:
                self.logger.debug("%s lists no formats: %s", self.endpoint.name, err)
            self.logger.debug(
                "Connected to %s, formats %s", self.endpoint.name, sorted(self.formats)
            )

    async def close(self) -> None:
        """Close the connection."""
        if link := self._link:
            self._link = None
            await link.close()

    async def claim(
        self, owner: object, release: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        """
        Take the output for a user, from the one that had it.

        :param owner: The new user.
        :param release: Called when another user takes the output.
        """
        if self._owner is not owner and (previous := self._release) is not None:
            self._owner = self._release = None
            await previous()
        self._owner = owner
        self._release = release

    def disown(self, owner: object) -> None:
        """
        Give the output up, when the user has it.

        :param owner: The user.
        """
        if self._owner is owner:
            self._owner = self._release = None

    def mark_active(self) -> None:
        """Note that the output plays now, so it keeps the input of the device."""
        self._last_active = time.monotonic()

    async def select_source(self) -> None:
        """Ask the device to switch its input to RAAT."""
        await self.link.command("select_source", "source", SOURCE_TIMEOUT)

    async def setup(self, pcm_format: PcmFormat) -> None:
        """
        Set the output up in a format; it starts on an empty stream at sample 0.

        :param pcm_format: The format.
        :raises LinkError: When the endpoint refuses the format.
        """
        self.output = None
        reply = await self.link.command(
            f"setup {pcm_format.sample_rate} {pcm_format.bit_depth} {pcm_format.channels}",
            "setup",
            SETUP_TIMEOUT,
        )
        if not reply.get("ok"):
            raise LinkError(f"{self.endpoint.name} refused {pcm_format}: {reply.get('err')}")
        self.output = pcm_format
        self.output_delay_ns = int(reply.get("delay") or 0)

    async def start(self, sample: int | None = None, at_ns: int | None = None) -> None:
        """
        Start the output.

        :param sample: The stream sample to start from; where it rests without one.
        :param at_ns: The device time to start at; as soon as it can without one.
        :raises LinkError: When the device refuses the start; the connection is closed then.
        """
        if at_ns is not None:
            command = f"start_at {sample} {at_ns}"
        else:
            command = "start" if sample is None else f"start {sample}"
        try:
            await self.link.command(command, "started")
        except LinkError:
            # the device can refuse every start of a session, after it switched inputs;
            # a new session with the input selected again recovers it
            self._last_active = 0.0
            await self.close()
            raise

    async def teardown(self) -> None:
        """Release the output of the device."""
        self.output = None
        if self.connected:
            await self.link.command("teardown", "torn_down")

    def _on_event(self, event: dict[str, Any]) -> None:
        name = event.get("evt")
        if name == "volume" and isinstance(state := event.get("state"), dict):
            self.volume_state = state
        elif name in ("output_lost", "disconnected"):
            self.output = None
            if name == "output_lost":
                self.logger.info("%s lost its output: %s", self.endpoint.name, event.get("reason"))
                # the device can refuse every start of a session that lost its output, after it
                # switched inputs; the next play starts a new one with the input selected again
                self._last_active = 0.0
                self._close_task = asyncio.get_running_loop().create_task(self.close())
        elif name == "stats" and event.get("playing"):
            self.mark_active()
        elif name == "control":
            self.logger.debug("%s control: %s", self.endpoint.name, event.get("args"))
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception:
                self.logger.exception("Error handling event %s", name)
