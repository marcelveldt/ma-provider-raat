"""The RAAT player provider: finds the endpoints in the network and registers a protocol for each."""

from __future__ import annotations

import asyncio
import ipaddress
from functools import partial
from typing import TYPE_CHECKING, ClassVar

from music_assistant.helpers.util import get_ip_addresses
from music_assistant.models.player_provider import PlayerProvider

from .bridge import RaatBridgeManager
from .player import RaatPlayer
from .sood import discover

if TYPE_CHECKING:
    from .sood import Endpoint

# seconds between two discovery rounds
DISCOVERY_INTERVAL = 30
# rounds an endpoint may miss before it counts as gone
MISSED_ROUNDS = 3


class RaatProvider(PlayerProvider):
    """Plays to RAAT endpoints."""

    # after AirPlay (10) and squeezelite (20), before Chromecast (30): a device with both
    # plays a RAAT stream rather than fetch one over Cast
    protocol_priority: ClassVar[int | None] = 25

    _bridge_manager: RaatBridgeManager
    _discovery_task: asyncio.Task[None] | None = None

    @property
    def bridge_manager(self) -> RaatBridgeManager:
        """Return the manager of the Sendspin bridges of the endpoints."""
        return self._bridge_manager

    async def handle_async_init(self) -> None:
        """Create the bridge manager."""
        self._bridge_manager = RaatBridgeManager(self)
        # discovery round an endpoint was last seen in, by protocol id
        self._seen: dict[str, int] = {}
        self._round = 0

    async def loaded_in_mass(self) -> None:
        """Start the periodic discovery."""
        self._discovery_task = self.mass.create_task(self._discovery_loop())

    async def unload(self, is_removed: bool = False) -> None:  # noqa: FBT001, FBT002 - the signature of the base
        """Stop discovery and the Sendspin bridges."""
        if self._discovery_task is not None:
            self._discovery_task.cancel()
        await self._bridge_manager.close()

    async def discover_players(self) -> None:
        """Register the known endpoints that have no attached protocol."""
        for protocol in self.protocols:
            if isinstance(protocol, RaatPlayer) and protocol.player is None:
                await self.mass.players.register(protocol)

    async def _discovery_loop(self) -> None:
        while True:
            self._round += 1
            try:
                local_ips = [
                    ip
                    for ip in await get_ip_addresses()
                    if not ipaddress.ip_address(ip).is_loopback
                ]
                found: dict[str, Endpoint] = {}
                await discover(local_ips, partial(_keep, found), self.logger)
                for endpoint in found.values():
                    await self._on_endpoint(endpoint)
                await self._forget_missing()
            except Exception:
                self.logger.exception("RAAT discovery failed")
            await asyncio.sleep(DISCOVERY_INTERVAL)

    async def _on_endpoint(self, endpoint: Endpoint) -> None:
        """Register an endpoint discovery found, or update the one registered."""
        protocol_id = f"raat_{endpoint.unique_id}"
        self._seen[protocol_id] = self._round
        if isinstance(protocol := self.get_protocol(protocol_id), RaatPlayer):
            if protocol.device.endpoint != endpoint or not protocol.available:
                protocol.update_endpoint(endpoint)
                protocol.update_state()
            if not protocol.device.connected:
                self.mass.create_task(protocol.connect())
            return
        if not self.mass.players.wants_protocol(protocol_id):
            return
        self.logger.info(
            "Discovered RAAT endpoint %s (%s %s) at %s",
            endpoint.name,
            endpoint.vendor,
            endpoint.model,
            endpoint.host,
        )
        await self.mass.players.register(RaatPlayer(self, protocol_id, endpoint))

    async def _forget_missing(self) -> None:
        """Unregister the endpoints that stopped answering."""
        for protocol_id, seen in list(self._seen.items()):
            if self._round - seen < MISSED_ROUNDS:
                continue
            del self._seen[protocol_id]
            if (protocol := self.get_protocol(protocol_id)) is not None:
                self.logger.info("RAAT endpoint %s is gone", protocol.display_name)
                await self.mass.players.unregister(protocol_id)


def _keep(found: dict[str, Endpoint], endpoint: Endpoint) -> None:
    """Keep the first answer of each endpoint."""
    found.setdefault(endpoint.unique_id, endpoint)
