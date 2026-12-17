"""Tests for the mesh library, with two hosts talking over loopback.

Host "real" stands in for a Caldera node: its room may lead groups. Host "bridge"
runs the rooms the integration would run. No Home Assistant is involved.
"""

from __future__ import annotations

import ast
import asyncio
from collections.abc import AsyncIterator, Callable
import contextlib
import ipaddress
import json
from pathlib import Path
import socket
import sys
import time

import pytest

from custom_components.caldera_bridge import snapjack
from custom_components.caldera_bridge.snapjack import (
    HostConfig,
    MeshHost,
    Peer,
    RoomConfig,
    Upstream,
    parse_beacon,
)
from custom_components.caldera_bridge.snapjack.const import RECONCILE_GRACE
from custom_components.caldera_bridge.snapjack.log import redact
from custom_components.caldera_bridge.snapjack.room import split_json

LOOPBACK = "127.0.0.1"
REAL, KITCHEN, OFFICE = (
    "11111111-1111-4111-8111-111111111111",
    "22222222-2222-4222-8222-222222222222",
    "33333333-3333-4333-8333-333333333333",
)


# Below the ports the system picks from, so that nothing else takes one between
# choosing and opening it; and never the same one twice.
PORTS = iter(range(20000, 30000))


def free_port(kind: int = socket.SOCK_STREAM) -> int:
    """Return a free port."""
    for port in PORTS:
        with contextlib.suppress(OSError), socket.socket(socket.AF_INET, kind) as sock:
            sock.bind((LOOPBACK, port))
            return port
    raise OSError("no free port")


def room_config(name: str, uuid: str) -> RoomConfig:
    """Return a room on free ports."""
    return RoomConfig(
        name, uuid, f"caldera-{uuid.replace('-', '')}", free_port(), free_port()
    )


class Recorder:
    """Listener that records what the application would hear."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, object]] = []

    def on_membership(self, room, source) -> None:
        self.events.append(("membership", room.name, source))

    def on_volume(self, room, volume) -> None:
        self.events.append(("volume", room.name, volume))


async def wait_for(check: Callable[[], bool], timeout: float = 5.0) -> None:
    """Wait until check() is true."""
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.02)


def loopback_config(**kwargs) -> HostConfig:
    """Return a host config for loopback, without multicast or GDM."""
    return HostConfig(
        ip=LOOPBACK,
        allowed=[ipaddress.ip_network("127.0.0.0/8")],
        enable_beacon=False,
        enable_gdm=False,
        **kwargs,
    )


@pytest.fixture
async def mesh(socket_enabled) -> AsyncIterator[tuple[MeshHost, MeshHost, Recorder]]:
    """Start a stand-in real node and a bridge with two rooms."""
    real_room = room_config("Real", REAL)
    real = MeshHost(loopback_config(allow_sources=True))
    real.add_room(real_room)
    recorder = Recorder()
    bridge = MeshHost(
        loopback_config(
            static_peers=[(LOOPBACK, real_room.mesh_port, real_room.companion_port)]
        ),
        listener=recorder,
    )
    bridge.add_room(room_config("Kitchen", KITCHEN))
    bridge.add_room(room_config("Office", OFFICE))
    await real.start()
    await bridge.start()
    try:
        # Both bridge rooms have dialed the real node and know who it is.
        await wait_for(
            lambda: (
                all(r.conn_for(REAL) for r in bridge.rooms.values())
                and len({c.remote_uuid for c in real.rooms[REAL].conns}) == 2
            )
        )
        yield real, bridge, recorder
    finally:
        await bridge.stop()
        await real.stop()


async def test_group_from_the_real_node(mesh) -> None:
    """A group the real node announces reaches the room it names, and only it."""
    real, bridge, recorder = mesh
    await real.rooms[REAL]._announce(REAL, [REAL, KITCHEN])
    await wait_for(lambda: bridge.rooms[KITCHEN].membership == REAL)
    assert bridge.rooms[OFFICE].membership is None
    assert recorder.events == [("membership", "Kitchen", REAL)]

    # The room reports its new route back, as the node builds its routes from it.
    await wait_for(lambda: real.peers[KITCHEN].state_source == REAL)

    await real.rooms[REAL]._announce(REAL, [REAL])
    await wait_for(lambda: bridge.rooms[KITCHEN].membership is None)
    assert recorder.events[-1] == ("membership", "Kitchen", None)
    await wait_for(lambda: real.peers[KITCHEN].state_source == KITCHEN)


async def test_volume_from_the_mesh_and_back(mesh) -> None:
    """SetSinkVolume reaches the listener; a local change is sent but not echoed."""
    real, bridge, recorder = mesh
    conn = real.rooms[REAL].conn_for(KITCHEN)
    await conn.send_method("SetSinkVolume", {"volume": 40})
    await wait_for(lambda: ("volume", "Kitchen", 40) in recorder.events)
    assert bridge.rooms[KITCHEN].volume == 40

    recorder.events.clear()
    await bridge.rooms[KITCHEN].set_volume(55)
    await wait_for(lambda: real.peers.get(KITCHEN) and real.peers[KITCHEN].volume == 55)
    assert recorder.events == []


async def test_join_and_leave_from_a_room(mesh) -> None:
    """A room joining keeps the members the group already has (experiment J)."""
    real, bridge, recorder = mesh
    await real.rooms[REAL]._announce(REAL, [REAL, KITCHEN])
    await wait_for(lambda: bridge.rooms[KITCHEN].membership == REAL)

    await bridge.rooms[OFFICE].join(REAL)
    await wait_for(lambda: real.groups.get(REAL) == [REAL, KITCHEN, OFFICE])
    assert bridge.rooms[OFFICE].membership == REAL

    await bridge.rooms[OFFICE].leave()
    await wait_for(lambda: real.groups.get(REAL) == [REAL, KITCHEN])
    assert bridge.rooms[OFFICE].membership is None
    # The room's own changes are not reported back to the application.
    assert ("membership", "Office", REAL) not in recorder.events


async def test_a_room_never_leads(mesh) -> None:
    """Grouping with a room as the source is refused: it has no audio to share."""
    _real, bridge, recorder = mesh
    assert not bridge.apply_sinks(
        KITCHEN, [KITCHEN, OFFICE], via="test", origin="remote"
    )
    assert bridge.rooms[OFFICE].membership is None
    assert recorder.events == []


async def test_companion_http(mesh) -> None:
    """The room answers /resources and timeline polls like a real idle node."""
    _real, bridge, _recorder = mesh
    room = bridge.rooms[KITCHEN]
    reader, writer = await asyncio.open_connection(LOOPBACK, room.config.companion_port)
    for path in ("/resources", "/player/timeline/poll?wait=0&commandID=7", "/nope"):
        writer.write(f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    await writer.drain()
    answers = []
    for _ in range(3):
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        length = int(head.lower().split("content-length: ")[1].split("\r\n")[0])
        answers.append(
            (head.split("\r\n")[0], (await reader.readexactly(length)).decode())
        )
    writer.close()
    assert answers[0][0] == "HTTP/1.1 200 OK"
    assert 'title="Kitchen"' in answers[0][1] and room.machine_id in answers[0][1]
    assert 'commandID="7"' in answers[1][1] and 'state="stopped"' in answers[1][1]
    assert answers[2][0] == "HTTP/1.1 404 Not Found"
    assert bridge.unknown[-1]["path"] == "/nope"


async def test_mesh_stream_lists_rooms_and_peer(mesh) -> None:
    """The mesh stream Plexamp reads lists the room, its sibling and the real node."""
    _real, bridge, _recorder = mesh
    await wait_for(lambda: bridge.peers.get(REAL) and bridge.peers[REAL].player)
    players = [p["uuid"] for p in bridge.players_for(bridge.rooms[KITCHEN])]
    assert players == [KITCHEN, OFFICE, REAL]
    routes = {
        r["playerUuid"]: r["sourceUuid"]
        for r in bridge.routes_for(bridge.rooms[KITCHEN])
    }
    assert routes[KITCHEN] == KITCHEN


async def test_unavailable_room_disconnects(mesh) -> None:
    """An unavailable room drops its connections and refuses new ones."""
    real, bridge, _recorder = mesh
    await bridge.rooms[OFFICE].set_available(False)
    await wait_for(lambda: not bridge.rooms[OFFICE].conns)
    await asyncio.sleep(0.2)
    assert OFFICE not in {c.remote_uuid for c in real.rooms[REAL].conns}


async def test_mesh_update_lists_no_rooms(mesh) -> None:
    """MeshUpdate never names our rooms: its addresses have no port (seen on 1.1.0)."""
    _real, bridge, _recorder = mesh
    bridge.peers[REAL].addresses = [{"address": LOOPBACK, "name": "lo"}]
    bridge.peers[REAL].last_beacon = time.monotonic()
    assert [r["uuid"] for r in bridge.mesh_update_data()] == [REAL]


async def test_reconcile_with_the_peers_routes(socket_enabled) -> None:
    """The peer's routes win, except just after a change (they may predate it)."""
    recorder = Recorder()
    host = MeshHost(loopback_config(), listener=recorder)
    room = host.add_room(room_config("Kitchen", KITCHEN))
    host.peers[REAL] = Peer(REAL, name="Real")

    host._on_peer_routes(
        [
            {"playerUuid": REAL, "sourceUuid": REAL},
            {"playerUuid": KITCHEN, "sourceUuid": REAL},
        ]
    )
    assert room.membership == REAL
    assert recorder.events == [("membership", "Kitchen", REAL)]
    assert host.groups[REAL] == [REAL, KITCHEN]

    # Right after that change a stale snapshot is ignored...
    host._on_peer_routes([{"playerUuid": KITCHEN, "sourceUuid": KITCHEN}])
    assert room.membership == REAL
    # ...but once the change has settled, the peer's view wins (the group dissolved
    # without a SetSinksForSource reaching the sinks, as seen on 1.1.0).
    room.membership_changed_at -= RECONCILE_GRACE
    if REAL in host._group_touched:
        host._group_touched[REAL] -= RECONCILE_GRACE
    host._on_peer_routes(
        [
            {"playerUuid": REAL, "sourceUuid": REAL},
            {"playerUuid": KITCHEN, "sourceUuid": KITCHEN},
        ]
    )
    assert room.membership is None
    assert recorder.events[-1] == ("membership", "Kitchen", None)
    assert host.groups[REAL] == [REAL]


async def test_gdm_answers_once_per_room(socket_enabled) -> None:
    """One GDM search is answered by every available room."""
    gdm_port = free_port(socket.SOCK_DGRAM)
    host = MeshHost(HostConfig(ip=LOOPBACK, enable_beacon=False, gdm_port=gdm_port))
    kitchen = host.add_room(room_config("Kitchen", KITCHEN))
    host.add_room(room_config("Office", OFFICE))
    await host.start()
    try:
        await kitchen.set_available(True)
        loop = asyncio.get_running_loop()
        replies: asyncio.Queue[bytes] = asyncio.Queue()

        class Client(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr) -> None:
                replies.put_nowait(data)

        transport, _ = await loop.create_datagram_endpoint(
            Client, local_addr=(LOOPBACK, 0)
        )
        transport.sendto(b"M-SEARCH * HTTP/1.1\r\n\r\n", (LOOPBACK, gdm_port))
        names = []
        for _ in range(2):
            reply = (await asyncio.wait_for(replies.get(), 2)).decode()
            names += [
                line[6:] for line in reply.split("\r\n") if line.startswith("Name: ")
            ]
        transport.close()
        assert sorted(names) == ["Kitchen", "Office"]
    finally:
        await host.stop()


def test_peer_expires_without_beacon_or_connection() -> None:
    """A peer is alive while it beacons, and gone soon after it stops."""
    host = MeshHost(loopback_config())
    peer = Peer(REAL, last_beacon=time.monotonic())
    host.peers[REAL] = peer
    assert host.live_peers() == [peer]
    peer.last_beacon -= 10
    assert host.live_peers() == []


def test_parse_beacon_and_split_json() -> None:
    """Parse the beacon captured from the real node, and multi-object frames."""
    data = json.dumps(
        {
            "available": True,
            "data": {
                "companionPort": 32500,
                "port": 1998,
                "proto": "tcp",
                "node": {
                    "addresses": [{"address": "192.0.2.1", "name": "wlan0"}],
                    "uuid": REAL,
                    "version": 1,
                },
            },
            "interval": 1000,
            "name": "C700 Stereo Caldera",
        }
    ).encode()
    assert parse_beacon(data) == {
        "uuid": REAL,
        "name": "C700 Stereo Caldera",
        "mesh_port": 1998,
        "companion_port": 32500,
        "addresses": [{"address": "192.0.2.1", "name": "wlan0"}],
    }
    assert parse_beacon(b"not json") is None
    assert split_json('{"a":1} {"b":2}') == [{"a": 1}, {"b": 2}]


def test_redact_tokens() -> None:
    """Plex tokens are redacted in strings, keys and nested values."""
    assert redact(
        {
            "query": "x=1&token=SECRET&y=2",
            "accessToken": "SECRET",
            "nested": ["X-Plex-Token: SECRET"],
            "xml": '<Timeline token="SECRET" port="1"/>',
        }
    ) == {
        "query": "x=1&token=REDACTED&y=2",
        "accessToken": "REDACTED",
        "nested": ["X-Plex-Token: REDACTED"],
        "xml": '<Timeline token="REDACTED" port="1"/>',
    }


async def test_pass_through_to_a_real_node(socket_enabled) -> None:
    """A room with an upstream forwards playback, but keeps its own volume."""
    seen: list[tuple[str, dict[str, str]]] = []

    async def upstream_server(reader, writer) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        start, *lines = head.strip().split("\r\n")
        headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in lines)}
        target = start.split(" ")[1]
        seen.append((target, headers))
        if target == "/resources":
            body = '<MediaContainer><Player machineIdentifier="caldera-real"/>'
        elif target.startswith("/player/timeline/poll"):
            body = (
                '<MediaContainer><Timeline type="music" state="playing" volume="100"/>'
            )
        else:
            body = ""
        writer.write(
            f"HTTP/1.1 200 OK\r\nContent-Type: text/xml\r\n"
            f"Content-Length: {len(body)}\r\n\r\n{body}".encode()
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(upstream_server, LOOPBACK, 0)
    upstream_port = server.sockets[0].getsockname()[1]
    recorder = Recorder()
    host = MeshHost(loopback_config(), listener=recorder)
    config = room_config("Living Room", KITCHEN)
    config.upstream = Upstream(LOOPBACK, upstream_port)
    room = host.add_room(config)
    host.add_room(room_config("Office", OFFICE))
    await host.start()
    try:

        async def get(target: str) -> tuple[str, str]:
            reader, writer = await asyncio.open_connection(
                LOOPBACK, config.companion_port
            )
            writer.write(
                f"GET {target} HTTP/1.1\r\nHost: x\r\n"
                "X-Plex-Target-Client-Identifier: ours\r\n"
                "X-Plex-Client-Identifier: phone\r\n\r\n".encode()
            )
            await writer.drain()
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            length = int(head.lower().split("content-length: ")[1].split("\r\n")[0])
            body = (await reader.readexactly(length)).decode()
            writer.close()
            return head.split("\r\n")[0], body

        status, _ = await get("/player/playback/playMedia?key=1&token=SECRET")
        assert status == "HTTP/1.1 200 OK"
        target, headers = seen[-1]
        assert target == "/player/playback/playMedia?key=1&token=SECRET"
        assert headers["x-plex-target-client-identifier"] == "caldera-real"
        assert headers["x-plex-client-identifier"] == "phone"

        await room.set_volume(35)
        _, body = await get("/player/timeline/poll?wait=0&commandID=3")
        assert 'volume="35"' in body and 'state="playing"' in body

        # Plexamp's volume control sets the room's speaker, not the real node.
        forwarded = len(seen)
        await get("/player/playback/setParameters?volume=60&commandID=4&type=music")
        assert room.volume == 60
        assert recorder.events == [("volume", "Living Room", 60)]
        assert len(seen) == forwarded

        # It may lead a group, unlike the other rooms.
        await get(
            f"/player/playback/setSinksForSource?source={KITCHEN}"
            f"&sinks={KITCHEN},{OFFICE}"
        )
        assert host.rooms[OFFICE].membership == KITCHEN

        # The real node is not listed to Plexamp: our room stands in for it.
        host.peers[REAL] = Peer(
            REAL, ip=LOOPBACK, last_beacon=time.monotonic(), player={"uuid": REAL}
        )
        assert REAL not in [p["uuid"] for p in host.players_for(room)]
        assert ("membership", "Office", KITCHEN) in recorder.events
        # Tokens never reach the log unredacted.
        assert "SECRET" not in json.dumps(list(host.events), default=str)
    finally:
        await host.stop()
        server.close()


def test_library_stands_alone() -> None:
    """The library imports only itself and the standard library."""
    root = Path(snapjack.__file__).parent
    files = list(root.rglob("*.py"))
    assert files
    outside = []
    for file in files:
        inside = len(file.relative_to(root).parts)  # dots that stay in the library
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module]
            elif isinstance(node, ast.ImportFrom) and node.level > inside:
                outside.append(f"{file.name}:{node.lineno}")
                continue
            else:
                continue
            outside += [
                f"{file.name}:{node.lineno} {name}"
                for name in names
                if name.partition(".")[0] not in sys.stdlib_module_names
            ]
    assert not outside
