"""Tests of the clock map and of where the bridge places the audio."""

import random

import pytest

from raat.bridge import bridge_format
from raat.clock import ChunkPlacer, ClockMapping, ClockSample, Timeline
from raat.device import PcmFormat

RATE = 48000
FRAME = 4


def _reading(server_us: float, rtt_us: int, ppm: float, offset_ns: int) -> ClockSample:
    """Return a reading of a device clock that runs `ppm` fast, with a symmetric round trip."""
    device_ns = offset_ns + round(server_us * 1000 * (1 + ppm / 1e6))
    return ClockSample(round(server_us - rtt_us / 2), round(server_us + rtt_us / 2), device_ns)


def test_clock_fit_tracks_offset_and_drift() -> None:
    """The fit finds the drift and maps server time onto the device clock within 0.1 ms."""
    rng = random.Random(1)  # noqa: S311 - jitter, not secrets
    mapping = ClockMapping()
    offset = 5_000_000_000_000
    start = 1_000_000_000.0
    for second in range(60):
        # every fifth reading waits behind other traffic on the way there
        delay = 30_000 if second % 5 == 0 else 0
        rtt = 2000 + rng.randint(0, 800) + delay
        sample = _reading(start + second * 1e6, rtt, -17.4, offset)
        mapping.add(ClockSample(sample.sent_us - delay, sample.received_us, sample.device_ns))
    assert mapping.ppm == pytest.approx(-17.4, abs=0.5)
    probe = start + 70e6
    expected = offset + probe * 1000 * (1 - 17.4e-6)
    assert abs(mapping.to_device_ns(probe) - expected) < 100_000
    assert mapping.to_server_us(mapping.to_device_ns(probe)) == pytest.approx(probe, abs=1)


def test_clock_assumes_one_rate_until_the_readings_span_long_enough() -> None:
    """A few readings give the offset; the slope stays nominal until they span 10 s."""
    mapping = ClockMapping()
    assert mapping.count == 0
    for i in range(5):
        mapping.add(_reading(1e9 + i * 100_000, 1000, 300, 42))
    assert (mapping.ready, mapping.ppm) == (True, 0)
    mapping.reset()
    assert (mapping.ready, mapping.count) == (False, 0)


def test_timeline_maps_device_time_to_samples() -> None:
    """A sample plays its period after the start sample, and back."""
    timeline = Timeline(sample=1000, device_ns=5_000_000_000, sample_rate=RATE)
    assert timeline.sample_at(5_000_000_000) == 1000
    assert timeline.sample_at(5_000_000_000 + 1_000_000_000) == 1000 + RATE
    assert timeline.device_ns_of(1000 + RATE // 2) == 5_500_000_000


def _chunk(frames: int, marker: int = 0) -> bytes:
    return bytes([marker]) * frames * FRAME


def test_placer_writes_contiguously_within_the_deadband() -> None:
    """Chunks whose stamps jitter a little follow each other without gap or overlap."""
    timeline = Timeline(0, 0, RATE)
    placer = ChunkPlacer(timeline, FRAME)
    chunk_ns = 1_000_000_000 * 960 // RATE
    position = 0
    for index in range(50):
        jitter = 10_000 if index % 2 else -10_000
        sample, data = placer.place(index * chunk_ns + jitter, _chunk(960))
        assert sample == position
        assert len(data) == 960 * FRAME
        position += 960


def test_placer_absorbs_drift_one_frame_per_chunk() -> None:
    """A device clock that runs fast gets a frame repeated now and then; a slow one a frame dropped."""
    for ppm, grows in ((-200, False), (200, True)):
        placer = ChunkPlacer(Timeline(0, 0, RATE), FRAME)
        stamp_ns = 0.0
        written = 0
        # 60 s of 20 ms chunks, stamped on a server clock that runs off by ppm
        for _ in range(3000):
            _sample, data = placer.place(stamp_ns * (1 + ppm / 1e6), _chunk(960))
            written += len(data) // FRAME
            stamp_ns += 20_000_000
        ideal = placer.timeline.sample_at(stamp_ns * (1 + ppm / 1e6))
        assert placer.next_sample is not None
        assert abs(ideal - placer.next_sample) <= placer.deadband + 1
        assert (written > 3000 * 960) == grows


def test_placer_jumps_to_a_stamp_far_off() -> None:
    """A chunk 20 ms or more away from where the last one ended is placed at its stamp."""
    placer = ChunkPlacer(Timeline(0, 0, RATE), FRAME)
    placer.place(0, _chunk(960))
    sample, data = placer.place(1_000_000_000, _chunk(960))
    assert sample == RATE
    assert len(data) == 960 * FRAME


def test_bridge_format() -> None:
    """The bridge plays 44.1 kHz in 24 bits where it can, else the nearest it has."""
    assert bridge_format([(44100, 16, 2), (44100, 24, 2)]) == PcmFormat(44100, 24)
    assert bridge_format([(48000, 24, 2), (96000, 24, 2)]) == PcmFormat(48000, 24)
    assert bridge_format([(44100, 16, 2)]) == PcmFormat(44100, 16)
    assert bridge_format([(96000, 32, 2)]) == PcmFormat(96000, 32)
    assert bridge_format([]) == PcmFormat(44100, 24)
