"""Tests of playback on a RAAT endpoint: local playback and the Sendspin bridge placement."""

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiosendspin.server.roles import AudioChunk
from music_assistant_models.player import PlayerMedia

from music_assistant.providers.sendspin.bridge_manager import SendspinBridgeManagerBase
from raat import bridge as bridge_module
from raat import device as device_module
from raat.bridge import SendspinRaatBridge
from raat.device import PcmFormat, RaatDevice
from raat.sood import Endpoint
from raat.stream import LocalStream
from tests.fake_endpoint import OUTPUT_DELAY_NS, FakeEndpoint

if TYPE_CHECKING:
    from music_assistant_models.media_items import AudioFormat

# the play head runs this much faster than real time
SPEED = 20.0


@pytest.fixture
async def fake() -> AsyncIterator[FakeEndpoint]:
    """Return a fake endpoint that plays fast."""
    endpoint = FakeEndpoint(speed=SPEED)
    await endpoint.start()
    yield endpoint
    await endpoint.close()


@pytest.fixture
async def device(fake: FakeEndpoint) -> AsyncIterator[RaatDevice]:
    """Return a device connected to the fake endpoint, which played a moment ago."""
    endpoint = Endpoint("id", "127.0.0.1", fake.port, "Fake", "Acme", "R1", "1")
    raat_device = RaatDevice(endpoint, logging.getLogger("test"))
    await raat_device.connect()
    raat_device.mark_active()
    yield raat_device
    await raat_device.close()


def _mass(formats: dict[str, tuple[int, int]]) -> Any:
    """Return a mass whose queue items have the given (sample rate, bit depth) by item id."""

    def get_item(_queue_id: str, item_id: str) -> Any:
        rate, bits = formats[item_id]
        audio_format = SimpleNamespace(sample_rate=rate, bit_depth=bits)
        return SimpleNamespace(streamdetails=SimpleNamespace(audio_format=audio_format))

    mass = MagicMock()
    mass.player_queues.get_item = get_item
    mass.streams.audio.get_stream_details = AsyncMock()
    return mass


def _media(item_id: str, seconds: float) -> PlayerMedia:
    return PlayerMedia(
        uri=item_id, source_id="queue", queue_item_id=item_id, duration=seconds, title=item_id
    )


async def _audio(media: PlayerMedia, audio_format: AudioFormat) -> AsyncGenerator[bytes]:
    """Return the audio of a media: its duration of silence, in pieces of 0.1 s."""
    assert media.duration is not None
    frame_bytes = audio_format.channels * audio_format.bit_depth // 8
    total = int(media.duration * audio_format.sample_rate)
    piece = audio_format.sample_rate // 10
    for start in range(0, total, piece):
        yield bytes(min(piece, total - start) * frame_bytes)


def _stream(
    mass: Any, device: RaatDevice, media: PlayerMedia, started: list[str] | None = None
) -> LocalStream:
    async def on_started() -> None:
        if started is not None:
            # the status a player sends then: only for an output that is set up
            started.append("set up" if device.output is not None else "not set up")

    stream = LocalStream(mass, device, media, _audio, on_started)
    device.add_listener(
        lambda event: (
            stream.on_stats(event["play_head"], playing=event["playing"])
            if event.get("evt") == "stats"
            else None
        )
    )
    return stream


async def test_same_format_items_play_gapless(fake: FakeEndpoint, device: RaatDevice) -> None:
    """Items in one format go into one stream, each starting on the frame after the one before."""
    mass = _mass({"a": (44100, 16), "b": (44100, 16)})
    started: list[str] = []
    stream = _stream(mass, device, _media("a", 2.0), started)
    stream.start()
    stream.set_next(_media("b", 1.5))
    await asyncio.wait_for(stream.finished.wait(), 10)
    assert stream.error is None
    assert fake.setups == [(44100, 16, 2)]
    assert "start 0" in fake.commands
    assert started
    assert fake.frames_at(fake.outputs[0]) == [(0, 88200 + 66150)]
    assert [(s.start, s.end) for s in stream.segments] == [(0, 88200), (88200, 88200 + 66150)]
    assert stream.play_head >= stream.write_head


async def test_format_change_sets_the_output_up_again(
    fake: FakeEndpoint, device: RaatDevice
) -> None:
    """An item in another format plays once the one before played out, on a new setup."""
    mass = _mass({"a": (44100, 16), "b": (96000, 24)})
    stream = _stream(mass, device, _media("a", 1.0))
    stream.start()
    stream.set_next(_media("b", 1.0))
    await asyncio.wait_for(stream.finished.wait(), 10)
    assert stream.error is None
    assert fake.setups == [(44100, 16, 2), (96000, 24, 2)]
    assert fake.frames_at(fake.outputs[0]) == [(0, 44100)]
    assert fake.frames_at(fake.outputs[1]) == [(0, 96000)]


async def test_feeder_stays_ahead_of_the_play_head(fake: FakeEndpoint, device: RaatDevice) -> None:
    """The audio sent runs at most the lead (plus one chunk) ahead of what plays."""
    fake.speed = 1.0
    mass = _mass({"a": (44100, 16)})
    stream = _stream(mass, device, _media("a", 30.0))
    stream.start()
    await asyncio.sleep(1.5)
    ahead = stream.write_head - stream.play_head
    await stream.stop()
    assert stream.write_head < 30 * 44100
    assert ahead <= (3.0 + 0.2) * 44100


async def test_pause_and_resume(fake: FakeEndpoint, device: RaatDevice) -> None:
    """A pause holds the play head; a resume plays on from it."""
    fake.speed = 1.0
    mass = _mass({"a": (44100, 16)})
    stream = _stream(mass, device, _media("a", 10.0))
    stream.start()
    await _until(lambda: stream.playing and stream.play_head > 4410)
    await stream.pause()
    held = fake.play_head()
    await asyncio.sleep(0.2)
    assert fake.play_head() == held
    current = stream.current()
    assert current is not None
    assert current[0].media.queue_item_id == "a"
    await stream.resume()
    assert fake.commands[-1] == "start"
    await asyncio.sleep(0.3)
    assert fake.play_head() > held
    await stream.stop()


async def test_new_media_in_the_same_format_flushes(fake: FakeEndpoint, device: RaatDevice) -> None:
    """Playing other media in the format of the output keeps the setup and drops what it held."""
    fake.speed = 1.0
    mass = _mass({"a": (44100, 16), "b": (44100, 16)})
    first = _stream(mass, device, _media("a", 10.0))
    first.start()
    await _until(lambda: first.playing and first.play_head > 4410)
    await first.stop()
    written = max(sample + frames for sample, frames in fake.outputs[0].writes)
    second = _stream(mass, device, _media("b", 0.5))
    second.start()
    await _until(lambda: bool(second.segments))
    assert fake.setups == [(44100, 16, 2)]
    assert "flush" in fake.commands
    # the stream goes on after all audio written before
    assert second.segments[0].start == written
    await second.stop()


async def test_fresh_output_waits_for_the_input(
    fake: FakeEndpoint, device: RaatDevice, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a long pause the output asks for the input and sends a status after its setup."""
    monkeypatch.setattr(device_module, "INPUT_KEPT_SECONDS", 0.0)
    monkeypatch.setattr(device_module, "INPUT_SWITCH_SECONDS", 0.05)
    mass = _mass({"a": (44100, 16)})
    started: list[str] = []
    stream = _stream(mass, device, _media("a", 0.5), started)
    stream.start()
    await asyncio.wait_for(stream.finished.wait(), 10)
    assert stream.error is None
    assert fake.commands.index("select_source") < fake.commands.index("setup 44100 16 2")
    assert started == ["set up", "set up"]


async def test_bridge_places_chunks_on_the_device_clock(
    fake: FakeEndpoint, device: RaatDevice
) -> None:
    """The output starts at the device time of the first chunk and takes the chunks after it in a row."""
    fake.speed = 1.0
    # the device clock runs on another timebase than the server clock
    fake.clock_offset_ns = 7_000_000_000_000
    provider = MagicMock()
    provider.logger = logging.getLogger("test")
    protocol = MagicMock()
    protocol.protocol_id = "raat_id"
    protocol.device = device
    protocol.player = None
    server = MagicMock()
    server.clock.now_us = lambda: time.monotonic_ns() // 1000
    bridge = SendspinRaatBridge(provider, protocol, server)
    bridge.format = PcmFormat(44100, 16)
    bridge._on_stream_start(MagicMock())  # noqa: SLF001 - what Sendspin calls
    first_us = server.clock.now_us() + 2_000_000
    chunk_frames = 882
    chunk_us = chunk_frames * 1_000_000 // 44100
    for index in range(20):
        bridge._on_audio_chunk(  # noqa: SLF001 - what Sendspin calls
            AudioChunk(
                data=bytes(chunk_frames * 4),
                timestamp_us=first_us + index * chunk_us,
                duration_us=chunk_us,
                byte_count=chunk_frames * 4,
            )
        )
    await _until(lambda: bool(fake.outputs and fake.outputs[0].writes))
    await asyncio.sleep(0.2)
    start = next(command for command in fake.commands if command.startswith("start_at"))
    _, sample, at_ns = start.split()
    assert sample == "0"
    expected_ns = first_us * 1000 + fake.clock_offset_ns
    # the clock map holds within a millisecond on localhost
    assert abs(int(at_ns) - expected_ns) < 1_000_000
    assert fake.frames_at(fake.outputs[0]) == [(0, 20 * chunk_frames)]
    assert bridge.clock.count >= 5
    await bridge.stop()
    assert fake.output is None
    assert fake.statuses[-1]["state"] == "stopped"


async def test_bridge_writes_no_further_ahead_than_its_window(
    fake: FakeEndpoint, device: RaatDevice
) -> None:
    """Audio Sendspin delivers far ahead waits until it is due within the write window."""
    fake.speed = 1.0
    provider = MagicMock()
    provider.logger = logging.getLogger("test")
    protocol = MagicMock()
    protocol.protocol_id = "raat_id"
    protocol.device = device
    protocol.player = None
    server = MagicMock()
    server.clock.now_us = lambda: time.monotonic_ns() // 1000
    bridge = SendspinRaatBridge(provider, protocol, server)
    bridge.format = PcmFormat(44100, 16)
    bridge._on_stream_start(MagicMock())  # noqa: SLF001 - what Sendspin calls
    first_us = server.clock.now_us() + 2_000_000
    # 30 s of audio in chunks of a second, all delivered at once
    for index in range(30):
        bridge._on_audio_chunk(  # noqa: SLF001 - what Sendspin calls
            AudioChunk(
                data=bytes(44100 * 4),
                timestamp_us=first_us + index * 1_000_000,
                duration_us=1_000_000,
                byte_count=44100 * 4,
            )
        )
    await _until(lambda: bool(fake.outputs and fake.outputs[0].writes))
    await asyncio.sleep(0.5)
    written = sum(frames for _, frames in fake.frames_at(fake.outputs[0]))
    # the first chunk plays 2 s from now, the window reaches 3 s ahead
    assert 44100 <= written <= 4 * 44100
    await bridge.stop()


async def test_bridge_sets_the_output_up_again_after_a_refused_start(
    fake: FakeEndpoint, device: RaatDevice, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start the device refuses makes the bridge start a new session and ask for the input."""
    monkeypatch.setattr(device_module, "INPUT_SWITCH_SECONDS", 0.05)
    fake.speed = 1.0
    fake.refuse_starts = 1
    provider = MagicMock()
    provider.logger = logging.getLogger("test")
    protocol = MagicMock()
    protocol.protocol_id = "raat_id"
    protocol.device = device
    protocol.player = None
    server = MagicMock()
    server.clock.now_us = lambda: time.monotonic_ns() // 1000
    bridge = SendspinRaatBridge(provider, protocol, server)
    bridge.format = PcmFormat(44100, 16)
    bridge._on_stream_start(MagicMock())  # noqa: SLF001 - what Sendspin calls
    first_us = server.clock.now_us() + 3_000_000
    for index in range(50):
        bridge._on_audio_chunk(  # noqa: SLF001 - what Sendspin calls
            AudioChunk(
                data=bytes(4410 * 4),
                timestamp_us=first_us + index * 100_000,
                duration_us=100_000,
                byte_count=4410 * 4,
            )
        )
    await _until(lambda: len(fake.outputs) == 2 and bool(fake.outputs[1].writes))
    assert fake.commands.count("select_source") == 1
    assert fake.commands.index("select_source") > fake.commands.index("setup 44100 16 2")
    assert fake.outputs[1].start_ns is not None
    await bridge.stop()


async def test_bridge_asks_the_lead_its_start_needs(device: RaatDevice) -> None:
    """A start asks a lead for the setup, or for the output delay once the output is set up."""
    provider = MagicMock()
    provider.logger = logging.getLogger("test")
    protocol = MagicMock()
    protocol.protocol_id = "raat_id"
    protocol.device = device
    protocol.player = None
    server = MagicMock()
    server.clock.now_us = lambda: time.monotonic_ns() // 1000
    bridge = SendspinRaatBridge(provider, protocol, server)
    bridge.format = PcmFormat(44100, 16)
    bridge._role = role = MagicMock()  # noqa: SLF001 - the role Sendspin gives
    bridge._on_stream_start(MagicMock())  # noqa: SLF001 - what Sendspin calls
    assert role.set_timing.call_args.kwargs["required_lead_time_ms"] == 2000
    await _until(lambda: bridge._ready)  # noqa: SLF001 - the output is set up
    bridge._on_stream_start(MagicMock())  # noqa: SLF001 - what Sendspin calls
    assert (
        role.set_timing.call_args.kwargs["required_lead_time_ms"]
        == OUTPUT_DELAY_NS // 1_000_000 + 300
    )
    await bridge.stop()


async def test_bridge_asks_a_long_lead_for_an_input_switch(
    fake: FakeEndpoint, device: RaatDevice, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start on a device that was quiet for a while asks a lead for the input switch too."""
    monkeypatch.setattr(device_module, "INPUT_KEPT_SECONDS", 1.0)
    monkeypatch.setattr(device_module, "INPUT_SWITCH_SECONDS", 1.0)
    device._last_active = 0.0  # noqa: SLF001 - quiet for a while
    provider = MagicMock()
    provider.logger = logging.getLogger("test")
    protocol = MagicMock()
    protocol.protocol_id = "raat_id"
    protocol.device = device
    protocol.player = None
    bridge = SendspinRaatBridge(provider, protocol, MagicMock())
    bridge.format = PcmFormat(44100, 16)
    bridge._role = role = MagicMock()  # noqa: SLF001 - the role Sendspin gives
    bridge._on_stream_start(MagicMock())  # noqa: SLF001 - what Sendspin calls
    assert role.set_timing.call_args.kwargs["required_lead_time_ms"] == 6500
    # a start during the input switch still waits for it
    await _until(lambda: "select_source" in fake.commands)
    bridge._on_stream_start(MagicMock())  # noqa: SLF001 - what Sendspin calls
    assert role.set_timing.call_args.kwargs["required_lead_time_ms"] == 6500
    await bridge.stop()


async def test_bridge_asks_the_warm_lead_once_the_output_plays(
    fake: FakeEndpoint, device: RaatDevice, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Once the output plays, the stream asks only the lead of the output delay, also after a loss.

    That lead is all it is kept ahead then, so a live source is not heard later than needed.
    """
    monkeypatch.setattr(device_module, "INPUT_SWITCH_SECONDS", 0.2)
    device._last_active = 0.0  # noqa: SLF001 - quiet for a while
    fake.speed = 1.0
    provider = MagicMock()
    provider.logger = logging.getLogger("test")
    protocol = MagicMock()
    protocol.protocol_id = "raat_id"
    protocol.device = device
    protocol.player = None
    server = MagicMock()
    server.clock.now_us = lambda: time.monotonic_ns() // 1000
    bridge = SendspinRaatBridge(provider, protocol, server)
    bridge.format = PcmFormat(44100, 16)
    bridge._role = role = MagicMock()  # noqa: SLF001 - the role Sendspin gives
    warm_ms = OUTPUT_DELAY_NS // 1_000_000 + 300
    bridge._on_stream_start(MagicMock())  # noqa: SLF001 - what Sendspin calls
    assert role.set_timing.call_args.kwargs["required_lead_time_ms"] == 6500
    # the output delay is only known once the output is set up
    assert role.set_timing.call_args.kwargs["min_buffer_ms"] == 1000
    first_us = server.clock.now_us() + 1_500_000
    for index in range(60):
        bridge._on_audio_chunk(  # noqa: SLF001 - what Sendspin calls
            AudioChunk(
                data=bytes(4410 * 4),
                timestamp_us=first_us + index * 100_000,
                duration_us=100_000,
                byte_count=4410 * 4,
            )
        )
    await _until(lambda: bool(fake.outputs and fake.outputs[0].start_ns is not None))
    assert fake.playing_statuses_without_output == 0
    assert role.set_timing.call_args.kwargs["required_lead_time_ms"] == warm_ms
    fake.emit({"evt": "output_lost", "reason": "source_deselected"})
    await _until(lambda: len(fake.outputs) == 2 and fake.outputs[1].start_ns is not None)
    assert fake.commands.count("select_source") == 2
    assert all(
        call.kwargs == {"required_lead_time_ms": warm_ms, "min_buffer_ms": warm_ms}
        for call in role.set_timing.call_args_list[1:]
    )
    await bridge.stop()


async def test_playing_output_keeps_the_input(device: RaatDevice) -> None:
    """An output that plays keeps the input of the device, however long ago it started."""
    device._last_active = 0.0  # noqa: SLF001 - quiet for a while
    assert device.input_switch_seconds > 0
    await device.setup(PcmFormat(44100, 16))
    await device.start()
    await _until(lambda: device.input_switch_seconds == 0)


async def test_lost_output_closes_the_session(fake: FakeEndpoint, device: RaatDevice) -> None:
    """A device that lost its output gets a new session and asks for the input on the next play."""
    fake.emit({"evt": "output_lost", "reason": "source_deselected"})
    await _until(lambda: not device.connected)
    assert device.input_switch_seconds > 0


async def test_bridge_reads_no_clock_after_a_lost_output(
    fake: FakeEndpoint, device: RaatDevice, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bridge that lost the output reads no clock until it set the output up again."""
    monkeypatch.setattr(bridge_module, "CLOCK_INTERVAL", 0.05)
    monkeypatch.setattr(device_module, "INPUT_SWITCH_SECONDS", 0.5)
    provider = MagicMock()
    provider.logger = logging.getLogger("test")
    protocol = MagicMock()
    protocol.protocol_id = "raat_id"
    protocol.device = device
    protocol.player = None
    server = MagicMock()
    server.clock.now_us = lambda: time.monotonic_ns() // 1000
    bridge = SendspinRaatBridge(provider, protocol, server)
    bridge.format = PcmFormat(44100, 16)
    bridge._on_stream_start(MagicMock())  # noqa: SLF001 - what Sendspin calls
    await _until(lambda: bridge._ready)  # noqa: SLF001 - the output is set up
    fake.emit({"evt": "output_lost", "reason": "source_deselected"})
    await _until(lambda: "select_source" in fake.commands)
    await _until(lambda: bridge._ready)  # noqa: SLF001 - set up again
    assert fake.clocks_without_output == 0
    await bridge.stop()


@pytest.mark.parametrize("other_carrier", [True, False])
async def test_bridge_gives_up_a_device_that_does_not_answer(
    fake: FakeEndpoint,
    device: RaatDevice,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    other_carrier: bool,  # noqa: FBT001 - a parameter of the test
) -> None:
    """
    A bridge that cannot get the output ready a few times in a row stops.

    RAAT is then unavailable for a while when another protocol of the device can play.
    """
    monkeypatch.setattr(device_module, "SOURCE_TIMEOUT", 0.1)
    device._last_active = 0.0  # noqa: SLF001 - quiet for a while
    fake.unanswered.add("select_source")
    provider = MagicMock()
    provider.logger = logging.getLogger("test")
    provider.bridge_manager.has_other_carrier.return_value = other_carrier
    protocol = MagicMock()
    protocol.protocol_id = "raat_id"
    protocol.display_name = "Fake"
    protocol.device = device
    protocol.player = None
    bridge = SendspinRaatBridge(provider, protocol, MagicMock())
    bridge.format = PcmFormat(44100, 16)
    bridge._on_stream_start(MagicMock())  # noqa: SLF001 - what Sendspin calls
    await _until(lambda: fake.commands.count("select_source") == bridge_module.MAX_FAILURES)
    await _until(lambda: not bridge._streaming)  # noqa: SLF001 - it stopped streaming
    await _until(lambda: device.owner is None)
    if other_carrier:
        protocol.make_unavailable.assert_called_once_with(bridge_module.GIVE_UP_SECONDS)
    else:
        protocol.make_unavailable.assert_not_called()
    assert "No reply to select_source within 0.1 s" in caplog.text
    await bridge.stop()


def test_other_carrier_is_an_attached_protocol_that_can_bridge() -> None:
    """Only another attached protocol that is switched on and can be bridged carries the output."""
    bridge_manager = object.__new__(bridge_module.RaatBridgeManager)
    bridge_manager.mass = MagicMock()
    switched_on = {"other": True}
    bridge_manager.mass.config.is_protocol_switched_on = switched_on.__getitem__
    protocol = MagicMock()
    protocol.player.attached_protocols = {"raat": protocol}
    assert not bridge_manager.has_other_carrier(protocol)

    other = MagicMock()
    other.protocol_id = "other"
    other.provider.bridge_manager = MagicMock(spec=SendspinBridgeManagerBase)
    other.provider.bridge_manager.qualifies.return_value = True
    protocol.player.attached_protocols = {"raat": protocol, "other": other}
    assert bridge_manager.has_other_carrier(protocol)
    switched_on["other"] = False
    assert not bridge_manager.has_other_carrier(protocol)
    switched_on["other"] = True
    other.available_for_playback = False
    assert not bridge_manager.has_other_carrier(protocol)
    other.available_for_playback = True
    other.provider.bridge_manager.qualifies.return_value = False
    assert not bridge_manager.has_other_carrier(protocol)


async def test_bridge_shows_what_plays(fake: FakeEndpoint, device: RaatDevice) -> None:
    """The device shows the artwork and the position of what the group plays."""
    fake.speed = 1.0
    provider = MagicMock()
    provider.logger = logging.getLogger("test")
    media = PlayerMedia(
        uri="a",
        title="A",
        image_url="http://image",
        elapsed_time=12.0,
        elapsed_time_last_updated=time.time(),
    )
    protocol = MagicMock()
    protocol.protocol_id = "raat_id"
    protocol.device = device
    # the elapsed time of a group runs on over all the media it played
    protocol.player = SimpleNamespace(current_media=media, corrected_elapsed_time=385.0)
    server = MagicMock()
    server.clock.now_us = lambda: time.monotonic_ns() // 1000
    bridge = SendspinRaatBridge(provider, protocol, server)
    bridge.format = PcmFormat(44100, 16)
    bridge._on_stream_start(MagicMock())  # noqa: SLF001 - what Sendspin calls
    bridge._on_audio_chunk(  # noqa: SLF001 - what Sendspin calls
        AudioChunk(
            data=bytes(4410 * 4),
            timestamp_us=server.clock.now_us() + 2_000_000,
            duration_us=100_000,
            byte_count=4410 * 4,
        )
    )
    await _until(lambda: bool(fake.outputs and fake.outputs[0].writes))
    protocol.show_artwork.assert_any_call(media, force=True)
    assert fake.statuses[-1]["seek"] == 12
    await bridge.stop()


async def _until(check: Callable[[], bool], timeout: float = 10) -> None:
    """Wait until a check holds."""
    async with asyncio.timeout(timeout):
        while not check():  # noqa: ASYNC110 - polls state that has no event
            await asyncio.sleep(0.01)
