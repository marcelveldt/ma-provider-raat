"""A RAAT endpoint in this process that acts like one running our script, for the tests."""

from __future__ import annotations

import asyncio
import json
import struct
import time
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from raat.link import (
    LL_KEEPALIVE,
    LL_REQUEST,
    LL_RESPONSE,
    MSG_ARTWORK,
    MSG_AUDIO,
    MSG_COMMAND,
    frame,
)

OUTPUT_DELAY_NS = 50_000_000


@dataclass
class Output:
    """The output as the script holds it."""

    rate: int
    bits: int
    channels: int
    # stream sample -> frames written there, in the order they came
    writes: list[tuple[int, int]] = field(default_factory=list)
    start_sample: int | None = None
    start_ns: int | None = None
    paused_sample: int = 0

    @property
    def frame_bytes(self) -> int:
        """Return the bytes of a frame."""
        return self.channels * self.bits // 8


class FakeEndpoint:
    """
    Serves the LL link on localhost and answers the commands of our script.

    The play head runs `speed` times faster than real time, so a test plays seconds of audio
    in a fraction of that.
    """

    def __init__(
        self,
        formats: list[tuple[int, int, int]] | None = None,
        speed: float = 1.0,
        clock_offset_ns: int = 0,
    ) -> None:
        """Initialize the endpoint; it listens after `start`."""
        self.formats = formats or [(44100, 16, 2), (44100, 24, 2), (96000, 24, 2)]
        self.speed = speed
        self.clock_offset_ns = clock_offset_ns
        self.commands: list[str] = []
        self.statuses: list[dict[str, Any]] = []
        self.artwork: list[bytes] = []
        self.setups: list[tuple[int, int, int]] = []
        self.output: Output | None = None
        self.outputs: list[Output] = []
        self.volume = {"type": "number", "min": 0, "max": 99, "step": 1, "value": 20, "mute": False}
        self.keepalives = 0
        # starts to refuse, as a device does in a session that went bad
        self.refuse_starts = 0
        self.clocks_without_output = 0
        self.playing_statuses_without_output = 0
        # its answer to our script: "InvalidCodeSignature" from firmware that only runs signed
        # scripts, "ScriptError" for a script that fails
        self.script_status = "Success"
        self.load_scripts = 0
        # the log of the device, as get_log reads it
        self.log: list[str] = []
        self.log_reads = 0
        # commands it never answers, as a device that stopped answering them
        self.unanswered: set[str] = set()
        self.port = 0
        self._server: asyncio.Server | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._stats_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Listen on a free port of localhost."""
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        """Stop listening and drop the connection."""
        if self._stats_task:
            self._stats_task.cancel()
        if self._writer:
            self._writer.close()
        if self._server:
            self._server.close()
            await self._server.wait_closed()

    def local_time(self) -> int:
        """Return the clock of the output, in ns."""
        return time.monotonic_ns() + self.clock_offset_ns

    def play_head(self) -> int:
        """Return the stream sample the output plays now."""
        output = self.output
        if output is None:
            return 0
        if output.start_ns is None or output.start_sample is None:
            return output.paused_sample
        elapsed = (self.local_time() - output.start_ns) * self.speed
        if elapsed < 0:
            return output.start_sample
        return output.start_sample + int(elapsed * output.rate / 1e9)

    def emit(self, event: dict[str, Any]) -> None:
        """Send an event to the server."""
        if self._writer is not None:
            self._writer.write(frame(MSG_COMMAND, json.dumps(event).encode()))

    def ping(self) -> None:
        """Send a keepalive to the server."""
        if self._writer is not None:
            self._writer.write(frame(LL_KEEPALIVE, b""))

    def frames_at(self, output: Output) -> list[tuple[int, int]]:
        """Return the writes of an output as (first sample, frames), merged where contiguous."""
        merged: list[tuple[int, int]] = []
        for sample, frames in output.writes:
            if merged and merged[-1][0] + merged[-1][1] == sample:
                merged[-1] = (merged[-1][0], merged[-1][1] + frames)
            else:
                merged.append((sample, frames))
        return merged

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # a new session starts without an output
        self.output = None
        if self._stats_task:
            self._stats_task.cancel()
        self._writer = writer
        self._stats_task = asyncio.create_task(self._stats())
        with suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                total, frame_type = struct.unpack(">II", await reader.readexactly(8))
                body = await reader.readexactly(total - 8)
                self._handle(frame_type, body)
                await writer.drain()

    def _handle(self, frame_type: int, body: bytes) -> None:
        if frame_type == LL_REQUEST:
            (request_id,) = struct.unpack_from(">I", body)
            request = json.loads(body[4:])
            assert self._writer is not None
            is_load = request.get("request") == "load_script"
            answer: dict[str, Any] = {"status": self.script_status if is_load else "Success"}
            if request.get("request") == "get_log":
                self.log_reads += 1
                answer = {
                    "entries": [
                        {"seq": seq, "time": 0, "text": text} for seq, text in enumerate(self.log)
                    ]
                }
            response = struct.pack(">IB", request_id, 1) + json.dumps(answer).encode()
            self._writer.write(frame(LL_RESPONSE, response))
            if is_load:
                assert "raat.session.message_handlers" in request["script"]
                self.load_scripts += 1
                self.log.append(f"new script with name={request['name']}")
                if self.script_status == "Success":
                    self.emit({"evt": "loaded", "volume": self.volume})
                else:
                    self.log.append(f"script failed: {self.script_status}")
        elif frame_type == LL_KEEPALIVE:
            self.keepalives += 1
        elif frame_type == MSG_AUDIO:
            (sample,) = struct.unpack_from(">q", body)
            assert self.output is not None
            self.output.writes.append((sample, (len(body) - 8) // self.output.frame_bytes))
        elif frame_type == MSG_ARTWORK:
            self.artwork.append(body)
        elif frame_type == MSG_COMMAND:
            self._command(body.decode())

    def _command(self, text: str) -> None:  # noqa: C901, PLR0912, PLR0915 - one branch per command
        if text.startswith("status "):
            self.statuses.append(status := json.loads(text[7:]))
            self.playing_statuses_without_output += (
                status.get("state") == "playing" and self.output is None
            )
            return
        self.commands.append(text)
        name, *args = text.split()
        if name in self.unanswered:
            return
        output = self.output
        if name == "select_source":
            self.emit({"evt": "source", "args": {"n": 0}})
        elif name == "setup":
            rate, bits, channels = (int(arg) for arg in args)
            self.setups.append((rate, bits, channels))
            self.output = Output(rate, bits, channels)
            self.outputs.append(self.output)
            self.emit({"evt": "setup", "ok": True, "delay": OUTPUT_DELAY_NS})
        elif name in ("start", "start_at"):
            assert output is not None
            self._halt()
            if self.refuse_starts > 0:
                self.refuse_starts -= 1
                self.emit({"evt": "error", "cmd": name, "msg": "INVALID_STATE"})
                return
            now = self.local_time()
            output.start_sample = int(args[0]) if args else output.paused_sample
            output.start_ns = int(args[1]) if name == "start_at" else now + OUTPUT_DELAY_NS
            self.emit({"evt": "started", "sample": output.start_sample, "local_time": now})
        elif name == "pause":
            self._halt()
            self.emit({"evt": "paused", "sample": output.paused_sample if output else 0})
        elif name == "flush":
            self._halt()
            if output is not None:
                ends = (sample + frames for sample, frames in output.writes)
                output.paused_sample = max([output.paused_sample, *ends])
            self.emit({"evt": "flushed", "sample": output.paused_sample if output else 0})
        elif name == "volume":
            self.volume["value"] = float(args[0])
            self.emit({"evt": "volume_set", "value": float(args[0])})
            self.emit({"evt": "volume", "state": self.volume})
        elif name == "mute":
            self.emit({"evt": "mute_set", "value": args[0] == "1"})
        elif name == "clock":
            if self.output is None:
                # a session without an output has no clock, as on a device
                self.clocks_without_output += 1
                self.emit({"evt": "error", "cmd": name, "msg": "no output"})
            else:
                self.emit({"evt": "clock", "id": args[0], "local_time": self.local_time()})
        elif name == "formats":
            self.emit({"evt": "formats", "list": [list(f) for f in self.formats]})
        elif name == "teardown":
            self.output = None
            self.emit({"evt": "torn_down"})

    def _halt(self) -> None:
        if (output := self.output) is not None and output.start_ns is not None:
            output.paused_sample = self.play_head()
            output.start_ns = output.start_sample = None

    async def _stats(self) -> None:
        while True:
            await asyncio.sleep(0.02)
            if self.output is not None:
                self.emit(
                    {
                        "evt": "stats",
                        "play_head": self.play_head(),
                        "playing": self.output.start_ns is not None,
                    }
                )
