"""
RAAT player provider for Music Assistant (experimental).

Plays to devices that take RAAT, alone or in a Sendspin group. The provider finds the endpoints
with SOOD, connects to each over its LL link and loads a small Lua script of its own into it,
which takes PCM audio, commands and metadata. The protocol was worked out by reverse
engineering; it is not endorsed by Roon.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .provider import RaatProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.enums import ProviderFeature
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

SUPPORTED_FEATURES: set[ProviderFeature] = set()


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize the provider."""
    return RaatProvider(mass, manifest, config, SUPPORTED_FEATURES)
