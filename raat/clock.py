"""Map the server clock onto the clock of a RAAT output, and server times onto stream samples."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

# samples kept for the fit
MAX_SAMPLES = 120
# samples whose round trip is this much longer than the shortest one are left out
RTT_SLACK_US = 2000
# the fit takes a slope of its own once the samples span this long; before that it assumes
# both clocks run at the same rate
MIN_SPAN_FOR_SLOPE_US = 10_000_000
# the slope (device ns per server us) is kept within this many ppm of the nominal rate
MAX_PPM = 500


@dataclass(frozen=True)
class ClockSample:
    """One reading of the device clock, bracketed by server-clock times."""

    sent_us: int
    received_us: int
    device_ns: int

    @property
    def rtt_us(self) -> int:
        """Return the round trip of the reading."""
        return self.received_us - self.sent_us

    @property
    def server_us(self) -> float:
        """Return the server time the device read its clock at, assuming a symmetric path."""
        return (self.sent_us + self.received_us) / 2


class ClockMapping:
    """
    A linear map from server time (µs) to device time (ns), fitted on clock readings.

    Readings with a long round trip are left out. The map is only valid for the output setup
    the readings were taken on: some devices start their clock again with every setup.
    """

    def __init__(self) -> None:
        """Initialize an empty map."""
        self._samples: deque[ClockSample] = deque(maxlen=MAX_SAMPLES)
        self._server_mean = 0.0
        self._device_mean = 0.0
        # device ns per server µs
        self._slope = 1000.0
        self._ready = False

    @property
    def ready(self) -> bool:
        """Return whether the map holds at least one reading."""
        return self._ready

    @property
    def ppm(self) -> float:
        """Return how much faster the device clock runs than the server clock, in ppm."""
        return (self._slope / 1000.0 - 1.0) * 1e6

    @property
    def count(self) -> int:
        """Return the number of readings held."""
        return len(self._samples)

    def reset(self) -> None:
        """Forget every reading."""
        self._samples.clear()
        self._slope = 1000.0
        self._ready = False

    def add(self, sample: ClockSample) -> None:
        """
        Add a reading and fit the map again.

        :param sample: The reading.
        """
        if sample.rtt_us < 0:
            return
        self._samples.append(sample)
        self._fit()

    def to_device_ns(self, server_us: float) -> int:
        """
        Return the device time of a server time.

        :param server_us: The server time in µs.
        """
        return round(self._device_mean + self._slope * (server_us - self._server_mean))

    def to_server_us(self, device_ns: float) -> float:
        """
        Return the server time of a device time.

        :param device_ns: The device time in ns.
        """
        return self._server_mean + (device_ns - self._device_mean) / self._slope

    def _fit(self) -> None:
        shortest = min(sample.rtt_us for sample in self._samples)
        good = [s for s in self._samples if s.rtt_us <= shortest + RTT_SLACK_US]
        xs = [s.server_us for s in good]
        ys = [float(s.device_ns) for s in good]
        x_mean = sum(xs) / len(xs)
        y_mean = sum(ys) / len(ys)
        slope = 1000.0
        if max(xs) - min(xs) >= MIN_SPAN_FOR_SLOPE_US:
            sxx = sum((x - x_mean) ** 2 for x in xs)
            sxy = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys, strict=True))
            fitted = sxy / sxx
            limit = 1000.0 * MAX_PPM / 1e6
            slope = min(max(fitted, 1000.0 - limit), 1000.0 + limit)
        self._server_mean, self._device_mean, self._slope = x_mean, y_mean, slope
        self._ready = True


@dataclass(frozen=True)
class Timeline:
    """Where an output started: the stream sample that plays at a device time."""

    sample: int
    device_ns: int
    sample_rate: int

    def sample_at(self, device_ns: float) -> int:
        """
        Return the stream sample that plays at a device time.

        :param device_ns: The device time in ns.
        """
        return self.sample + round((device_ns - self.device_ns) * self.sample_rate / 1e9)

    def device_ns_of(self, sample: int) -> int:
        """
        Return the device time a stream sample plays at.

        :param sample: The stream sample index.
        """
        return self.device_ns + round((sample - self.sample) * 1e9 / self.sample_rate)


class ChunkPlacer:
    """
    Places chunks of audio stamped with device times at stream samples.

    A chunk follows the one before it without a gap or an overlap as long as its stamp agrees
    with that within `deadband` samples. Beyond that a frame is repeated or dropped per chunk
    until they agree again, which absorbs the drift between the clocks. A chunk that is
    `jump` samples or more off is placed at its stamp as it is.
    """

    def __init__(self, timeline: Timeline, frame_bytes: int) -> None:
        """
        Initialize the placement on a timeline.

        :param timeline: Where the output started.
        :param frame_bytes: The bytes of one frame.
        """
        self.timeline = timeline
        self.frame_bytes = frame_bytes
        rate = timeline.sample_rate
        self.deadband = max(1, rate // 2000)
        self.jump = rate // 50
        # the sample after the last frame placed
        self.next_sample: int | None = None

    def place(self, device_ns: float, pcm: bytes) -> tuple[int, bytes]:
        """
        Return the stream sample to write a chunk at, with the audio to write there.

        :param device_ns: The device time the first frame of the chunk is due at.
        :param pcm: The audio of the chunk, whole frames.
        """
        ideal = self.timeline.sample_at(device_ns)
        expected = self.next_sample
        sample, data = ideal, pcm
        if expected is not None and abs(ideal - expected) < self.jump:
            sample = expected
            error = ideal - expected
            if error > self.deadband:
                data = pcm[: self.frame_bytes] + pcm
            elif error < -self.deadband and len(pcm) > self.frame_bytes:
                data = pcm[self.frame_bytes :]
        self.next_sample = sample + len(data) // self.frame_bytes
        return sample, data
