"""Pass Plexamp's playback requests through to a real Caldera node.

A room with an upstream presents itself in Plexamp, while the real node (the
upstream) does the playing. Requests are forwarded unchanged except for the
target header; they can carry Plex tokens, which are never logged unredacted.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
from typing import Any

from .ws import STREAM_ERRORS, read_http_head

# Plexamp's own volume controls; a room with an upstream keeps these for itself.
VOLUME_PARAM = "volume"
# Request headers passed on to the upstream; the rest are not needed.
FORWARD_HEADERS = (
    "user-agent",
    "accept",
    "x-plex-client-identifier",
    "x-plex-device-name",
)
# Fields of the upstream's mesh `players` entry that describe its playback.
IDENTITY_FIELDS = {
    "address",
    "alive",
    "companionPort",
    "host",
    "meshVersion",
    "playerIdentifier",
    "playerName",
    "updateAvailable",
    "uuid",
    "version",
    "volume",
}
_VOLUME_ATTR = re.compile(r'(<Timeline type="music"[^>]*?\svolume=")\d+(")')
_MACHINE_ID = re.compile(r'machineIdentifier="([^"]+)"')


@dataclass
class Upstream:
    """The real node a room passes playback to.

    Give its address, or its mesh uuid to find the address from its beacon.
    """

    ip: str = ""
    companion_port: int = 32500
    machine_id: str = ""  # learned from its /resources
    uuid: str = ""


@dataclass
class Response:
    """An upstream answer."""

    status: str
    headers: dict[str, str]
    body: bytes


async def http_get(
    ip: str,
    port: int,
    target: str,
    headers: dict[str, str],
    seconds: float = 15.0,
) -> Response:
    """Send one GET and return the answer; the connection is not reused."""
    reader, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), 5)
    try:
        lines = [f"GET {target} HTTP/1.1", f"Host: {ip}:{port}", "Connection: close"]
        lines += [f"{k}: {v}" for k, v in headers.items()]
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        await writer.drain()

        async def read() -> Response:
            start, head, _raw = await read_http_head(reader)
            status = start.split(" ", 1)[1] if " " in start else "502 Bad Gateway"
            if head.get("transfer-encoding", "").lower() == "chunked":
                body = b""
                while True:
                    size = int((await reader.readline()).strip() or b"0", 16)
                    if not size:
                        break
                    body += await reader.readexactly(size)
                    await reader.readline()
            elif "content-length" in head:
                body = await reader.readexactly(int(head["content-length"] or 0))
            else:
                body = await reader.read()
            return Response(status, head, body)

        return await asyncio.wait_for(read(), seconds)
    finally:
        writer.close()


async def fetch_machine_id(upstream: Upstream) -> str:
    """Learn the upstream's Plex machine identifier from its /resources."""
    response = await http_get(upstream.ip, upstream.companion_port, "/resources", {})
    match = _MACHINE_ID.search(response.body.decode("utf-8", "replace"))
    if not match:
        raise ValueError("no machineIdentifier in /resources")
    upstream.machine_id = match.group(1)
    return upstream.machine_id


async def forward(upstream: Upstream, target: str, headers: dict[str, str]) -> Response:
    """Pass a request to the upstream, addressed to it instead of to the room."""
    try:
        if not upstream.machine_id:
            await fetch_machine_id(upstream)
        out = {k: v for k, v in headers.items() if k in FORWARD_HEADERS}
        out["x-plex-target-client-identifier"] = upstream.machine_id
        return await http_get(upstream.ip, upstream.companion_port, target, out)
    except STREAM_ERRORS as err:
        return Response("502 Bad Gateway", {}, repr(err).encode())


def own_volume_in_timeline(body: bytes, volume: int) -> bytes:
    """Report the room's volume in the upstream's music timeline."""
    text = body.decode("utf-8", "replace")
    return _VOLUME_ATTR.sub(rf"\g<1>{volume}\g<2>", text).encode()


def playback_fields(player: dict[str, Any] | None) -> dict[str, Any]:
    """Return the playback part of the upstream's `players` entry."""
    if not player:
        return {}
    return {k: v for k, v in player.items() if k not in IDENTITY_FIELDS}
