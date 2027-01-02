"""
The connection to a RAAT endpoint: the LL framed TCP link and our endpoint script on it.

The endpoint runs the Lua script in `endpoint.lua`, which this module loads on connect. The
script takes text commands, audio and artwork as session messages and sends JSON events back.
"""

from __future__ import annotations

import asyncio
import json
import logging
import struct
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from music_assistant.constants import VERBOSE_LOG_LEVEL

LL_REQUEST = 0x80000001
LL_RESPONSE = 0x80000002
LL_KEEPALIVE = 0x80000003
LL_BEGIN_KEEPALIVE = 0x80000004
# session messages (to and from our script) have a type below this
LL_SESSION_LIMIT = 0x80000000

MSG_COMMAND = 1
MSG_AUDIO = 2
MSG_ARTWORK = 3

SCRIPT_NAME = "music_assistant.lua"
SCRIPT = Path(__file__).with_name("endpoint.lua")

CONNECT_TIMEOUT = 10.0
COMMAND_TIMEOUT = 10.0
KEEPALIVE_INTERVAL_MS = 2000
KEEPALIVE_TIMEOUT_MS = 10000
LOG_TIMEOUT = 3.0
# the most lines of the log of the endpoint a refused script reports
LOG_LINES = 20

type EventCallback = Callable[[dict[str, Any]], None]


class LinkError(Exception):
    """The endpoint refused a request or the connection is gone."""


class ScriptRefusedError(LinkError):
    """
    The endpoint does not run our script.

    Either its firmware only runs signed scripts (`signed_only`), or the script fails to load or
    run on it; the message holds the answer of the endpoint, and in the latter case the lines of
    its log about the script.
    """

    def __init__(self, message: str, *, signed_only: bool) -> None:
        """
        Initialize the error.

        :param message: What the endpoint answered, with the lines of its log about the script.
        :param signed_only: Whether the firmware only runs signed scripts.
        """
        super().__init__(message)
        self.signed_only = signed_only


def frame(frame_type: int, body: bytes) -> bytes:
    """
    Return an LL frame.

    :param frame_type: The type of the frame.
    :param body: Its body.
    """
    return struct.pack(">II", 8 + len(body), frame_type) + body


def audio_message(sample: int, pcm: bytes) -> bytes:
    """
    Return the body of an audio message.

    :param sample: The stream sample index the first frame of the audio is written at.
    :param pcm: Interleaved little-endian PCM.
    """
    return struct.pack(">q", sample) + pcm


class RaatLink:
    """One connection to a RAAT endpoint with our script loaded."""

    def __init__(
        self, host: str, port: int, on_event: EventCallback, logger: logging.Logger
    ) -> None:
        """
        Initialize the link; nothing is sent before `connect`.

        :param host: The address of the endpoint.
        :param port: Its TCP port.
        :param on_event: Called for every event of the script, also the replies.
        :param logger: The logger to log to.
        """
        self.host = host
        self.port = port
        self._on_event = on_event
        self._logger = logger
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task[None] | None = None
        self._next_request_id = 1
        self._requests: dict[int, asyncio.Future[dict[str, Any]]] = {}
        # the replies awaited per event name, oldest first
        self._waiters: dict[str, deque[asyncio.Future[dict[str, Any]]]] = {}
        # command name -> the event that answers it, to fail its waiter when the command fails
        self._replies: dict[str, str] = {}
        self._closed = asyncio.Event()

    @property
    def connected(self) -> bool:
        """Return whether the link is open."""
        return self._writer is not None and not self._closed.is_set()

    async def connect(self) -> dict[str, Any]:
        """
        Open the connection and load our script.

        :return: The event the script sends once it is loaded.
        :raises ScriptRefusedError: When the endpoint refuses the script.
        :raises LinkError: When the endpoint does not run the script.
        :raises OSError: When the connection cannot be made.
        :raises TimeoutError: When the endpoint does not answer in time.
        """
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), CONNECT_TIMEOUT
            )
        except TimeoutError as err:
            raise TimeoutError(
                f"No connection to {self.host}:{self.port} within {CONNECT_TIMEOUT:g} s"
            ) from err
        self._read_task = asyncio.create_task(self._read_loop())
        self._send(
            LL_BEGIN_KEEPALIVE, struct.pack(">II", KEEPALIVE_INTERVAL_MS, KEEPALIVE_TIMEOUT_MS)
        )
        loaded = self._expect("loaded")
        script = await asyncio.to_thread(SCRIPT.read_text, encoding="utf-8")
        try:
            result = await self.request(
                {
                    "request": "load_script",
                    "name": SCRIPT_NAME,
                    "script": script,
                    "keypair": None,
                    "signature": None,
                }
            )
            self._logger.debug("load_script on %s: %s", self.host, result)
            if (status := result.get("status")) != "Success":
                signed_only = status == "InvalidCodeSignature"
                message = f"load_script answered {result}"
                if not signed_only and (lines := await self._script_log()):
                    message += "; the log of the endpoint:\n  " + "\n  ".join(lines)
                raise ScriptRefusedError(message, signed_only=signed_only)  # noqa: TRY301 - closes the link like any failure here
            try:
                return await asyncio.wait_for(loaded, COMMAND_TIMEOUT)
            except TimeoutError as err:
                raise LinkError(f"The endpoint did not run the script: {result}") from err
        except BaseException:
            loaded.cancel()
            await self.close()
            raise

    async def close(self) -> None:
        """Close the connection."""
        if self._read_task is not None and self._read_task is not asyncio.current_task():
            self._read_task.cancel()
        if self._writer is not None:
            self._writer.close()
            with suppress(Exception):
                await self._writer.wait_closed()
        self._shut()

    async def wait_closed(self) -> None:
        """Wait until the connection is gone."""
        await self._closed.wait()

    async def request(
        self, payload: dict[str, Any], timeout: float = COMMAND_TIMEOUT
    ) -> dict[str, Any]:
        """
        Send a JSON request to the endpoint itself and return its final response.

        :param payload: The request.
        :param timeout: Seconds to wait for the response.
        :raises TimeoutError: When no response comes within the timeout.
        """
        request_id = self._next_request_id
        self._next_request_id += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._requests[request_id] = future
        self._send(LL_REQUEST, struct.pack(">I", request_id) + json.dumps(payload).encode())
        try:
            return await asyncio.wait_for(future, timeout)
        except TimeoutError as err:
            raise TimeoutError(
                f"No response to {payload.get('request')} within {timeout:g} s"
            ) from err
        finally:
            self._requests.pop(request_id, None)

    async def command(
        self, text: str, reply: str | None = None, timeout: float = COMMAND_TIMEOUT
    ) -> dict[str, Any]:
        """
        Send a command to our script, and wait for its reply when one is given.

        :param text: The command line.
        :param reply: The name of the event that answers it.
        :param timeout: Seconds to wait for the reply.
        :return: The reply, empty without one.
        :raises LinkError: When the command fails on the endpoint.
        :raises TimeoutError: When no reply comes within the timeout.
        """
        if reply is None:
            self._send(MSG_COMMAND, text.encode())
            return {}
        name = text.split(maxsplit=1)[0]
        self._replies[name] = reply
        waiter = self._expect(reply)
        self._send(MSG_COMMAND, text.encode())
        try:
            return await asyncio.wait_for(waiter, timeout)
        except TimeoutError as err:
            waiter.cancel()
            raise TimeoutError(f"No reply to {name} within {timeout:g} s") from err

    def send_status(self, status: dict[str, Any]) -> None:
        """
        Send a transport status (what plays, its state and position) to the endpoint.

        :param status: The status.
        """
        self._send(MSG_COMMAND, b"status " + json.dumps(status).encode())

    def send_audio(self, sample: int, pcm: bytes) -> None:
        """
        Send audio to write into the stream of the output.

        :param sample: The stream sample index of the first frame.
        :param pcm: Interleaved little-endian PCM in the format of the output.
        """
        self._send(MSG_AUDIO, audio_message(sample, pcm))

    def send_artwork(self, mime: str, image: bytes) -> None:
        """
        Send the artwork of what plays.

        :param mime: The type of the image.
        :param image: The image.
        """
        self._send(MSG_ARTWORK, mime.encode() + b" " + image)

    async def drain(self) -> None:
        """Wait until what was sent left the write buffer."""
        if self._writer is None:
            raise LinkError("Not connected")
        await self._writer.drain()

    def _expect(self, event: str) -> asyncio.Future[dict[str, Any]]:
        """Return a future for the next event of a name."""
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._waiters.setdefault(event, deque()).append(future)
        return future

    def _send(self, frame_type: int, body: bytes) -> None:
        if not self.connected:
            raise LinkError(f"Not connected to {self.host}")
        assert self._writer is not None
        if frame_type == MSG_COMMAND and self._logger.isEnabledFor(VERBOSE_LOG_LEVEL):
            self._logger.log(VERBOSE_LOG_LEVEL, "To %s: %s", self.host, body.decode())
        self._writer.write(frame(frame_type, body))

    def _dispatch(self, frame_type: int, body: bytes) -> None:
        """Handle one frame from the endpoint."""
        if frame_type == LL_RESPONSE:
            (request_id,) = struct.unpack_from(">I", body)
            response = json.loads(body[5:])
            if (future := self._requests.get(request_id)) and not future.done():
                future.set_result(response)
            return
        if frame_type == LL_KEEPALIVE:
            # the endpoint drops the link when it hears nothing back within the timeout
            self._send(LL_KEEPALIVE, b"")
            return
        if frame_type >= LL_SESSION_LIMIT:
            # frames we do not use
            return
        try:
            event = json.loads(body)
        except ValueError:
            self._logger.debug("Unreadable message of type %s from %s", frame_type, self.host)
            return
        name = event.get("evt")
        if name != "stats":
            self._logger.log(VERBOSE_LOG_LEVEL, "From %s: %s", self.host, event)
        if isinstance(name, str):
            self._answer(name, event)
        if name == "error":
            self._logger.warning("RAAT endpoint %s reported an error: %s", self.host, event)
            if (reply := self._replies.get(event.get("cmd"))) is not None:
                self._answer(reply, LinkError(str(event.get("msg"))))
        self._on_event(event)

    def _answer(self, event: str, result: dict[str, Any] | Exception) -> None:
        """Hand an event, or the failure of the command that expects it, to its oldest waiter."""
        waiters = self._waiters.get(event)
        while waiters:
            future = waiters.popleft()
            if not future.done():
                if isinstance(result, Exception):
                    future.set_exception(result)
                else:
                    future.set_result(result)
                return

    async def _script_log(self) -> list[str]:
        """Return what the endpoint logged about our script, or its last lines without that."""
        try:
            response = await self.request({"request": "get_log", "min_seq": 0}, LOG_TIMEOUT)
            lines = [str(entry["text"]) for entry in response["entries"]]
        except (LinkError, TimeoutError, KeyError, TypeError) as err:
            self._logger.debug("No log of %s: %s", self.host, err)
            return []
        marker = f"name={SCRIPT_NAME}"
        starts = [index for index, line in enumerate(lines) if marker in line]
        start = starts[-1] if starts else max(0, len(lines) - LOG_LINES)
        return lines[start : start + LOG_LINES]

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                header = await self._reader.readexactly(8)
                total, frame_type = struct.unpack(">II", header)
                body = await self._reader.readexactly(total - 8)
                self._dispatch(frame_type, body)
        except (asyncio.IncompleteReadError, OSError) as err:
            self._logger.debug("Connection to %s lost: %s", self.host, err)
        finally:
            self._shut()

    def _shut(self) -> None:
        """Mark the link closed and fail whatever still waits on it."""
        if self._closed.is_set():
            return
        self._closed.set()
        error = LinkError(f"Connection to {self.host} closed")
        for future in self._requests.values():
            if not future.done():
                future.set_exception(error)
        for waiters in self._waiters.values():
            for future in waiters:
                if not future.done():
                    future.set_exception(error)
        self._waiters.clear()
        self._on_event({"evt": "disconnected"})
