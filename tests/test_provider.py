"""Tests of the provider, loaded by a real server, with an endpoint in this process."""

import asyncio
import importlib
from collections.abc import AsyncGenerator, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, PropertyMock

from music_assistant_models.enums import PlaybackState, ProviderTier
from music_assistant_models.player import PlayerMedia

from music_assistant.mass import MusicAssistant
from music_assistant.providers.sendspin.bridge_manager import SendspinBridgeManagerBase
from raat.sood import Endpoint
from tests import DOMAIN
from tests.fake_endpoint import FakeEndpoint

if TYPE_CHECKING:
    import pytest
    from music_assistant_models.media_items import AudioFormat


async def test_provider_loads(mass: MusicAssistant) -> None:
    """The server knows the provider from this repository as a community provider."""
    assert mass.get_provider_manifest(DOMAIN).tier == ProviderTier.COMMUNITY


async def test_discovered_endpoint_plays(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An endpoint that discovery finds becomes a player that takes volume and plays audio."""
    fake = FakeEndpoint(speed=10.0)
    await fake.start()
    endpoint = Endpoint("fake-1", "127.0.0.1", fake.port, "Fake receiver", "Acme", "R1", "1")

    async def discover(_local_ips: list[str], on_endpoint: Callable[[Endpoint], None]) -> None:
        on_endpoint(endpoint)

    # the module the server loads the provider as; discovery never reaches the network
    module = importlib.import_module(f"music_assistant.providers.{DOMAIN}.provider")
    monkeypatch.setattr(module, "discover", discover)
    try:
        step = await mass.config.setup_provider(DOMAIN)
        assert step.result is not None
        protocol = await _wait_for(lambda: mass.players.get_protocol("raat_fake-1"))
        assert type(protocol).__name__ == "RaatPlayer"
        player = await _wait_for(lambda: protocol.player)
        await _wait_for(lambda: protocol.volume_level is not None)
        assert protocol.volume_level == 20

        await mass.players.cmd_volume_set(player.player_id, 50)
        await _wait_for(lambda: fake.volume["value"] == 50)

        protocol.device.mark_active()
        monkeypatch.setattr(protocol, "_get_audio", _silence)
        monkeypatch.setattr(protocol, "show_artwork", MagicMock())
        media = PlayerMedia(uri="test", title="Test", duration=2, image_url="http://image")
        await protocol.play_media(media)
        assert protocol.playback_state == PlaybackState.PLAYING
        await _wait_for(lambda: protocol.playback_state == PlaybackState.IDLE, 20)
        assert fake.setups == [(44100, 16, 2)]
        assert fake.frames_at(fake.outputs[0]) == [(0, 2 * 44100)]
        assert any(status["state"] == "playing" for status in fake.statuses)
        assert fake.statuses[-1]["state"] == "stopped"
        # the setup of the output shows the artwork of the device again
        protocol.show_artwork.assert_any_call(media, force=True)
    finally:
        await fake.close()


async def test_new_media_replaces_the_stream_that_plays(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Media played over media that plays keeps the player playing."""
    fake = FakeEndpoint()
    await fake.start()
    endpoint = Endpoint("fake-2", "127.0.0.1", fake.port, "Fake receiver", "Acme", "R1", "1")

    async def discover(_local_ips: list[str], on_endpoint: Callable[[Endpoint], None]) -> None:
        on_endpoint(endpoint)

    module = importlib.import_module(f"music_assistant.providers.{DOMAIN}.provider")
    monkeypatch.setattr(module, "discover", discover)
    try:
        await mass.config.setup_provider(DOMAIN)
        protocol = await _wait_for(lambda: mass.players.get_protocol("raat_fake-2"))
        await _wait_for(lambda: protocol.player)
        protocol.device.mark_active()
        monkeypatch.setattr(protocol, "_get_audio", _silence)
        await protocol.play_media(PlayerMedia(uri="first", title="First", duration=2))
        await _wait_for(lambda: fake.output is not None and fake.output.start_ns is not None)
        await protocol.play_media(PlayerMedia(uri="second", title="Second", duration=2))
        await asyncio.sleep(0.5)
        assert protocol.playback_state == PlaybackState.PLAYING
        assert protocol.current_media is not None
        assert protocol.current_media.title == "Second"
        assert all(status["state"] != "stopped" for status in fake.statuses)
    finally:
        await fake.close()


async def test_endpoint_that_refuses_the_script_is_unavailable(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An endpoint that refuses our script is no output and has no bridge until it changes."""
    fake = FakeEndpoint()
    fake.refuse_script = True
    await fake.start()
    endpoint = Endpoint("fake-3", "127.0.0.1", fake.port, "Fake receiver", "Acme", "R1", "1")

    async def discover(_local_ips: list[str], on_endpoint: Callable[[Endpoint], None]) -> None:
        on_endpoint(endpoint)

    module = importlib.import_module(f"music_assistant.providers.{DOMAIN}.provider")
    monkeypatch.setattr(module, "discover", discover)
    monkeypatch.setattr(module, "DISCOVERY_INTERVAL", 0.5)
    try:
        await mass.config.setup_provider(DOMAIN)
        protocol = await _wait_for(lambda: mass.players.get_protocol("raat_fake-3"))
        await _wait_for(lambda: protocol.player)
        await _wait_for(lambda: not protocol.available, 2)
        bridge_manager = protocol.provider.bridge_manager
        await _wait_for(lambda: bridge_manager.get_bridge(protocol.protocol_id) is None, 2)
        # later discovery rounds leave it alone
        await asyncio.sleep(2)
        assert fake.load_scripts == 1
        assert not protocol.available
        assert bridge_manager.get_bridge(protocol.protocol_id) is None

        # other firmware, which runs the script
        fake.refuse_script = False
        endpoint = replace(endpoint, raat_version="2")
        await _wait_for(lambda: protocol.device.connected, 5)
        assert protocol.available
        assert fake.load_scripts == 2
        await _wait_for(lambda: bridge_manager.get_bridge(protocol.protocol_id) is not None, 5)
    finally:
        await fake.close()


async def test_unavailable_endpoint_stays_so_until_the_time_is_up(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An endpoint made unavailable for a while has no bridge then, also over discovery rounds."""
    fake = FakeEndpoint()
    await fake.start()
    endpoint = Endpoint("fake-4", "127.0.0.1", fake.port, "Fake receiver", "Acme", "R1", "1")

    async def discover(_local_ips: list[str], on_endpoint: Callable[[Endpoint], None]) -> None:
        on_endpoint(endpoint)

    module = importlib.import_module(f"music_assistant.providers.{DOMAIN}.provider")
    monkeypatch.setattr(module, "discover", discover)
    monkeypatch.setattr(module, "DISCOVERY_INTERVAL", 0.2)
    try:
        await mass.config.setup_provider(DOMAIN)
        protocol = await _wait_for(lambda: mass.players.get_protocol("raat_fake-4"))
        await _wait_for(lambda: protocol.player)
        bridge_manager = protocol.provider.bridge_manager
        await _wait_for(lambda: bridge_manager.get_bridge(protocol.protocol_id) is not None, 5)

        protocol.make_unavailable(2.0)
        assert not protocol.available
        await _wait_for(lambda: bridge_manager.get_bridge(protocol.protocol_id) is None, 1)
        # discovery rounds leave it unavailable
        await asyncio.sleep(1)
        assert not protocol.available
        assert bridge_manager.get_bridge(protocol.protocol_id) is None

        await _wait_for(lambda: protocol.available, 3)
        await _wait_for(lambda: bridge_manager.get_bridge(protocol.protocol_id) is not None, 5)

        # a detach ends it, so an attach again starts afresh
        protocol.make_unavailable(60.0)
        await protocol.on_detach()
        assert protocol.available
    finally:
        await fake.close()


async def test_unavailable_endpoint_comes_back_once_its_player_stops(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An endpoint made unavailable stays so after its time while its player plays."""
    fake = FakeEndpoint()
    await fake.start()
    endpoint = Endpoint("fake-5", "127.0.0.1", fake.port, "Fake receiver", "Acme", "R1", "1")

    async def discover(_local_ips: list[str], on_endpoint: Callable[[Endpoint], None]) -> None:
        on_endpoint(endpoint)

    module = importlib.import_module(f"music_assistant.providers.{DOMAIN}.provider")
    monkeypatch.setattr(module, "discover", discover)
    player_module = importlib.import_module(f"music_assistant.providers.{DOMAIN}.player")
    monkeypatch.setattr(player_module, "UNAVAILABLE_RECHECK_SECONDS", 0.2)
    try:
        await mass.config.setup_provider(DOMAIN)
        protocol = await _wait_for(lambda: mass.players.get_protocol("raat_fake-5"))
        player = await _wait_for(lambda: protocol.player)
        # the player plays its Sendspin output over another protocol of the device
        playback_state = PropertyMock(return_value=PlaybackState.PLAYING)
        monkeypatch.setattr(type(player), "playback_state", playback_state)

        protocol.make_unavailable(0.5)
        await asyncio.sleep(1.5)
        assert not protocol.available

        playback_state.return_value = PlaybackState.IDLE
        await _wait_for(lambda: protocol.available, 2)
    finally:
        await fake.close()


async def test_other_carrier_is_an_attached_protocol_that_can_bridge(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only another attached protocol that is switched on and can be bridged carries the output."""
    fake = FakeEndpoint()
    await fake.start()
    endpoint = Endpoint("fake-6", "127.0.0.1", fake.port, "Fake receiver", "Acme", "R1", "1")

    async def discover(_local_ips: list[str], on_endpoint: Callable[[Endpoint], None]) -> None:
        on_endpoint(endpoint)

    module = importlib.import_module(f"music_assistant.providers.{DOMAIN}.provider")
    monkeypatch.setattr(module, "discover", discover)
    try:
        await mass.config.setup_provider(DOMAIN)
        protocol = await _wait_for(lambda: mass.players.get_protocol("raat_fake-6"))
        player = await _wait_for(lambda: protocol.player)
        bridge_manager = protocol.provider.bridge_manager
        assert not bridge_manager.has_other_carrier(protocol)

        other = MagicMock()
        other.protocol_id = "other"
        other.provider.bridge_manager = MagicMock(spec=SendspinBridgeManagerBase)
        other.provider.bridge_manager.qualifies.return_value = True
        monkeypatch.setattr(
            type(player),
            "attached_protocols",
            PropertyMock(return_value={protocol.protocol_id: protocol, "other": other}),
        )
        switched_on = {"other": True}
        monkeypatch.setattr(
            mass.config, "is_protocol_switched_on", lambda protocol_id: switched_on[protocol_id]
        )
        assert bridge_manager.has_other_carrier(protocol)
        switched_on["other"] = False
        assert not bridge_manager.has_other_carrier(protocol)
    finally:
        await fake.close()


async def _silence(_media: PlayerMedia, audio_format: AudioFormat) -> AsyncGenerator[bytes]:
    """Return two seconds of silence in the format asked for."""
    frame_bytes = audio_format.channels * audio_format.bit_depth // 8
    for _ in range(20):
        yield bytes(audio_format.sample_rate // 10 * frame_bytes)


async def _wait_for(check: Callable[[], Any], timeout: float = 30) -> Any:
    """Return the first truthy result of a check, polled until the timeout."""
    async with asyncio.timeout(timeout):
        while not (result := check()):  # noqa: ASYNC110 - polls state that has no event
            await asyncio.sleep(0.05)
    return result
