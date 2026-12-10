"""Tests of the provider, loaded by a real server, with an endpoint in this process."""

import asyncio
import importlib
from collections.abc import AsyncGenerator, Callable
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

from music_assistant_models.enums import PlaybackState, ProviderTier
from music_assistant_models.player import PlayerMedia

from music_assistant.mass import MusicAssistant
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
