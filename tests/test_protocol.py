"""Tests of SOOD, the LL link and the helpers of the player."""

import asyncio
import logging
import struct
from typing import Any

import pytest

from music_assistant.constants import VERBOSE_LOG_LEVEL
from raat.bridge import packed_pcm
from raat.device import PcmFormat, RaatDevice, choose_format
from raat.link import LL_REQUEST, MSG_AUDIO, RaatLink, audio_message, frame
from raat.player import control_command, status_message, to_device_volume, to_volume_level
from raat.sood import RAAT_SERVICE_ID, Endpoint, decode, encode, query_packets
from tests.fake_endpoint import FakeEndpoint

REPLY = {
    "service_id": RAAT_SERVICE_ID,
    "unique_id": "abc-123",
    "tcp_port": "9200",
    "vendor": "Acme",
    "model": "Receiver 1",
    "raat_version": "1.1.40",
}


def test_sood_round_trip() -> None:
    """A packet decodes to the kind and properties it was encoded with."""
    packet = encode("R", REPLY)
    assert packet.startswith(b"SOOD\x02R")
    assert decode(packet) == ("R", REPLY)


def test_sood_null_value_and_garbage() -> None:
    """A value of length 0xFFFF is absent; anything that is not SOOD decodes to None."""
    packet = encode("R", {"a": "1"}) + b"\x01b\xff\xff"
    assert decode(packet) == ("R", {"a": "1", "b": None})
    assert decode(b"HTTP/1.1 200 OK") is None
    assert decode(b"SOOD\x02R\x05ab") is None


def test_query_packets_ask_for_raat() -> None:
    """The queries name the RAAT service, under both keys, with one transaction id."""
    decoded = [decode(packet) for packet in query_packets()]
    assert [packet[0] for packet in decoded if packet] == ["Q", "Q"]
    props = [packet[1] for packet in decoded if packet]
    assert props[0]["query_service_id"] == RAAT_SERVICE_ID
    assert props[1]["service_id"] == RAAT_SERVICE_ID
    assert props[0]["_tid"] == props[1]["_tid"]


def test_endpoint_from_reply() -> None:
    """A reply of RAAT gives an endpoint; one of another service or without a port none."""
    endpoint = Endpoint.from_reply(REPLY, "192.0.2.10")
    assert endpoint == Endpoint(
        "abc-123", "192.0.2.10", 9200, "Acme Receiver 1", "Acme", "Receiver 1", "1.1.40"
    )
    assert Endpoint.from_reply({**REPLY, "service_id": "other"}, "192.0.2.10") is None
    assert Endpoint.from_reply({**REPLY, "tcp_port": None}, "192.0.2.10") is None
    named = Endpoint.from_reply({**REPLY, "name": "Living"}, "192.0.2.10")
    assert named is not None
    assert named.name == "Living"


def test_ll_framing() -> None:
    """A frame holds its total length and type; audio starts with its sample index."""
    assert frame(LL_REQUEST, b"abc") == struct.pack(">II", 11, LL_REQUEST) + b"abc"
    body = audio_message(-1, b"\x01\x02")
    assert body == b"\xff" * 8 + b"\x01\x02"
    assert frame(MSG_AUDIO, body)[:8] == struct.pack(">II", 18, 2)


def test_choose_format() -> None:
    """The format of the audio where the endpoint takes it, else the nearest above, else the best."""
    supported = [(44100, 16, 2), (44100, 24, 2), (96000, 24, 2), (48000, 24, 6)]
    assert choose_format(supported, 44100, 16) == PcmFormat(44100, 16)
    assert choose_format(supported, 44100, 24) == PcmFormat(44100, 24)
    assert choose_format(supported, 88200, 24) == PcmFormat(96000, 24)
    assert choose_format(supported, 48000, 16) == PcmFormat(96000, 24)
    assert choose_format(supported, 192000, 32) == PcmFormat(96000, 24)
    assert choose_format([], 96000, 24) == PcmFormat(44100, 16)


def test_volume_mapping() -> None:
    """Levels of 0..100 map onto the range and step of the device, and back."""
    state = {"min": 0, "max": 99, "step": 1, "value": 50}
    assert to_device_volume(0, state) == 0
    assert to_device_volume(100, state) == 99
    assert to_device_volume(50, state) == 50
    assert to_volume_level(state) == 51
    decibels = {"min": -80, "max": 0, "step": 0.5, "value": -40}
    assert to_device_volume(50, decibels) == -40
    assert to_volume_level(decibels) == 50
    assert to_volume_level({"min": 0, "max": 0, "value": 0}) is None
    assert to_volume_level({}) is None


def test_control_command() -> None:
    """The buttons of a device map onto player commands, whatever shape the event has."""
    assert control_command(["play"]) == "cmd_play"
    assert control_command({"1": "PlayPause", "n": 1}) == "cmd_play_pause"
    assert control_command([{"control": "next"}]) == "cmd_next_track"
    assert control_command(["previous_track"]) == "cmd_previous_track"
    assert control_command(["volume_up"]) is None


def test_status_message() -> None:
    """The status names what plays on the lines the device shows."""
    from music_assistant_models.player import PlayerMedia  # noqa: PLC0415

    media = PlayerMedia(uri="x", title="Song", artist="Band", album="Album", duration=200)
    status = status_message("playing", media, 12.4)
    assert status["state"] == "playing"
    assert status["seek"] == 12
    assert status["now_playing"]["one_line"] == "Song - Band"
    assert status["now_playing"]["three_line_subsubtitle"] == "Album"
    assert status["now_playing"]["length"] == 200
    assert "now_playing" not in status_message("stopped", None, 0)


async def test_link_connects_and_reads_formats() -> None:
    """The device loads the script, reads the formats and the volume, and sets the output up."""
    fake = FakeEndpoint()
    await fake.start()
    endpoint = Endpoint("id", "127.0.0.1", fake.port, "Fake", "Acme", "R1", "1")
    device = RaatDevice(endpoint, logging.getLogger("test"))
    try:
        await device.connect()
        assert device.connected
        assert sorted(device.formats) == sorted(fake.formats)
        assert device.volume_state is not None
        assert device.volume_state["max"] == 99
        await device.setup(PcmFormat(96000, 24))
        assert device.output == PcmFormat(96000, 24)
        assert device.output_delay_ns == 50_000_000
        assert fake.setups == [(96000, 24, 2)]
        await device.teardown()
        assert device.output is None
    finally:
        await device.close()
        await fake.close()


async def test_link_answers_keepalives() -> None:
    """The link answers each keepalive of the endpoint, which drops a silent link."""
    fake = FakeEndpoint()
    await fake.start()
    link = RaatLink("127.0.0.1", fake.port, lambda _event: None, logging.getLogger("test"))
    try:
        await link.connect()
        fake.ping()
        for _ in range(50):
            if fake.keepalives:
                break
            await asyncio.sleep(0.01)
        assert fake.keepalives == 1
    finally:
        await link.close()
        await fake.close()


async def test_link_logs_to_its_logger(caplog: pytest.LogCaptureFixture) -> None:
    """The link logs to the logger it is given, at verbose every command and event but stats."""
    caplog.set_level(VERBOSE_LOG_LEVEL, logger="test.link")
    fake = FakeEndpoint()
    await fake.start()
    events: list[dict[str, Any]] = []
    link = RaatLink("127.0.0.1", fake.port, events.append, logging.getLogger("test.link"))
    try:
        await link.connect()
        await link.command("setup 44100 16 2", "setup")
        # the fake sends stats once its output is set up
        for _ in range(50):
            if any(event["evt"] == "stats" for event in events):
                break
            await asyncio.sleep(0.01)
    finally:
        await link.close()
        await fake.close()
    assert any(event["evt"] == "stats" for event in events)
    messages = [record.getMessage() for record in caplog.records if record.name == "test.link"]
    assert "load_script on 127.0.0.1: {'status': 'Success'}" in messages
    assert "To 127.0.0.1: setup 44100 16 2" in messages
    assert "From 127.0.0.1: {'evt': 'setup', 'ok': True, 'delay': 50000000}" in messages
    assert not [message for message in messages if "'stats'" in message]


async def test_link_timeout_names_the_command() -> None:
    """A command the endpoint does not answer in time fails with its name and the timeout."""
    fake = FakeEndpoint()
    fake.unanswered.add("select_source")
    await fake.start()
    link = RaatLink("127.0.0.1", fake.port, lambda _event: None, logging.getLogger("test"))
    try:
        await link.connect()
        with pytest.raises(TimeoutError, match=r"^No reply to select_source within 0.05 s$"):
            await link.command("select_source", "source", 0.05)
    finally:
        await link.close()
        await fake.close()


def test_packed_pcm() -> None:
    """24-bit audio in 32-bit containers is packed to three bytes a sample; other depths pass."""
    s32 = struct.pack("<2i", 0x12345600, -256)
    assert packed_pcm(s32, 24) == bytes([0x56, 0x34, 0x12, 0xFF, 0xFF, 0xFF])
    assert packed_pcm(b"\x01\x02", 16) == b"\x01\x02"
