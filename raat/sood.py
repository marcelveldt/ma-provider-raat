"""SOOD: the discovery protocol RAAT endpoints answer on UDP port 9003."""

from __future__ import annotations

import asyncio
import logging
import socket
import struct
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

SOOD_PORT = 9003
SOOD_GROUP = "239.255.90.90"
RAAT_SERVICE_ID = "5e2042ad-9bc5-4508-be92-ff68f19bdc93"

_MAGIC = b"SOOD\x02"
# a value of this length is absent (null)
_NULL_LENGTH = 0xFFFF


@dataclass(frozen=True)
class Endpoint:
    """A RAAT endpoint that answered a SOOD query."""

    unique_id: str
    host: str
    port: int
    name: str
    vendor: str
    model: str
    raat_version: str

    @classmethod
    def from_reply(cls, props: Mapping[str, str | None], host: str) -> Endpoint | None:
        """
        Return the endpoint a SOOD reply describes, None for a reply of another service.

        :param props: The properties of the reply.
        :param host: The address the reply came from.
        """
        if props.get("service_id") != RAAT_SERVICE_ID:
            return None
        try:
            port = int(props.get("tcp_port") or "")
        except ValueError:
            return None
        vendor = props.get("vendor") or ""
        model = props.get("model") or ""
        name = props.get("name") or props.get("display_name") or f"{vendor} {model}".strip()
        return cls(
            unique_id=props.get("unique_id") or host,
            host=host,
            port=port,
            name=name or host,
            vendor=vendor,
            model=model,
            raat_version=props.get("raat_version") or "",
        )


def encode(kind: str, props: dict[str, str]) -> bytes:
    """
    Return a SOOD packet.

    :param kind: "Q" for a query, "R" for a reply.
    :param props: The properties the packet holds.
    """
    out = bytearray(_MAGIC + kind.encode())
    for key, value in props.items():
        k, v = key.encode(), value.encode()
        out += struct.pack(">B", len(k)) + k + struct.pack(">H", len(v)) + v
    return bytes(out)


def decode(data: bytes) -> tuple[str, dict[str, str | None]] | None:
    """
    Return the kind and properties of a SOOD packet, None for anything else.

    :param data: The datagram.
    """
    if len(data) < 6 or not data.startswith(_MAGIC):
        return None
    props: dict[str, str | None] = {}
    pos = 6
    try:
        while pos < len(data):
            key_length = data[pos]
            key = data[pos + 1 : pos + 1 + key_length].decode(errors="replace")
            pos += 1 + key_length
            (value_length,) = struct.unpack_from(">H", data, pos)
            pos += 2
            if value_length == _NULL_LENGTH:
                props[key] = None
                continue
            props[key] = data[pos : pos + value_length].decode(errors="replace")
            pos += value_length
    except IndexError, struct.error:
        return None
    return chr(data[5]), props


def query_packets() -> list[bytes]:
    """Return the query packets that ask RAAT endpoints to answer."""
    transaction_id = str(uuid.uuid4())
    return [
        encode("Q", {"_tid": transaction_id, key: RAAT_SERVICE_ID})
        for key in ("query_service_id", "service_id")
    ]


async def discover(
    local_ips: list[str],
    on_endpoint: Callable[[Endpoint], None],
    logger: logging.Logger,
    timeout: float = 3.0,
) -> None:
    """
    Query the networks of the given local addresses for RAAT endpoints.

    :param local_ips: The IPv4 addresses of this host to query from.
    :param on_endpoint: Called for every answer of an endpoint.
    :param logger: The logger to log to.
    :param timeout: How long to listen for answers, in seconds.
    """
    loop = asyncio.get_running_loop()
    transports: list[asyncio.DatagramTransport] = []
    packets = query_packets()
    for local_ip in local_ips:
        try:
            sock = _query_socket(local_ip)
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _ReplyProtocol(on_endpoint), sock=sock
            )
        except OSError as err:
            logger.debug("Cannot query for RAAT endpoints from %s: %s", local_ip, err)
            continue
        transports.append(transport)
        for target in (SOOD_GROUP, "255.255.255.255"):
            for packet in packets:
                with suppress(OSError):
                    transport.sendto(packet, (target, SOOD_PORT))
    try:
        await asyncio.sleep(timeout)
    finally:
        for transport in transports:
            transport.close()


def _query_socket(local_ip: str) -> socket.socket:
    """Return a UDP socket that sends queries out of the interface of a local address."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(local_ip))
        sock.bind((local_ip, 0))
        sock.setblocking(False)  # noqa: FBT003
    except OSError:
        sock.close()
        raise
    return sock


class _ReplyProtocol(asyncio.DatagramProtocol):
    """Hands the RAAT endpoints that answer to a callback."""

    def __init__(self, on_endpoint: Callable[[Endpoint], None]) -> None:
        self._on_endpoint = on_endpoint

    def datagram_received(self, data: bytes, addr: tuple[str | Any, int]) -> None:
        if (packet := decode(data)) is None or packet[0] != "R":
            return
        if endpoint := Endpoint.from_reply(packet[1], addr[0]):
            self._on_endpoint(endpoint)
