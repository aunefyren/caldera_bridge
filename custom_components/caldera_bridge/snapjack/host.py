"""A host for several virtual rooms on one IP address.

One beacon socket and one GDM responder answer for every room; each room has its own
mesh and Companion ports. The host keeps the table of real peers, the group state,
and reconciles it with the peers' own mesh event streams, which are the truth (a
group was seen to dissolve without any SetSinksForSource reaching its sinks).
"""

from __future__ import annotations

import asyncio
from collections import deque
import contextlib
from dataclasses import dataclass, field
import datetime
import ipaddress
import json
import logging
import socket
import struct
import time
from typing import Any, Protocol

from . import payloads
from .const import (
    BEACON_INTERVAL,
    BEACON_PORT,
    DIAL_INTERVAL,
    GDM_PORT,
    MESH_STREAM,
    MULTICAST_GROUP,
    PEER_TIMEOUT,
    RECONCILE_GRACE,
)
from .log import redact
from .room import Room, RoomConfig
from .ws import STREAM_ERRORS, read_http_head

_LOGGER = logging.getLogger(__name__)


@dataclass
class HostConfig:
    """Network settings shared by all rooms of a host."""

    ip: str
    allowed: list[ipaddress.IPv4Network] = field(default_factory=list)
    version: str = "1.1.0"  # app version, as a real 1.1.0 node reports it
    hello_version: str = "1.0.0"  # observed in Hello on 1.1.0
    node_state_version: str = "1.0.0"  # observed in SetNodeState/SetState on 1.1.0
    mesh_version: str = "2.0.0"
    iface_name: str = "eth0"
    beacon_port: int = BEACON_PORT
    gdm_port: int = GDM_PORT
    enable_beacon: bool = True
    enable_gdm: bool = True
    # (ip, mesh_port, companion_port) of peers to use without a beacon.
    static_peers: list[tuple[str, int, int]] = field(default_factory=list)
    # Rooms never lead groups in v1 (they have no audio to share). Tests turn this on
    # to let a room stand in for a real node.
    allow_sources: bool = False


@dataclass
class Peer:
    """Another node of the mesh (normally a real Caldera node)."""

    uuid: str
    name: str = ""
    ip: str = ""
    mesh_port: int | None = None
    companion_port: int | None = None
    addresses: list[dict[str, str]] = field(default_factory=list)
    last_beacon: float = float("-inf")  # monotonic
    player: dict[str, Any] | None = None  # its own entry in its `players` event
    route: dict[str, Any] | None = None  # its own entry in its `routes` event
    volume: int | None = None
    state_source: str | None = None  # the source it last reported in SetNodeState


class Listener(Protocol):
    """What the application hears about; changes it made itself are not echoed."""

    def on_membership(self, room: Room, source: str | None) -> None:
        """Handle a room joining the group of `source`, or leaving its group (None)."""

    def on_volume(self, room: Room, volume: int) -> None:
        """Handle a room's volume being changed from the mesh (0-100)."""


class _Udp(asyncio.DatagramProtocol):
    def __init__(self, callback: Any) -> None:
        self.callback = callback

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            self.callback(data, addr)
        except Exception:  # a bad packet must not stop the endpoint
            _LOGGER.exception("Error handling a datagram from %s", addr[0])

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("UDP error: %s", exc)


def _udp_socket(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.bind(("", port))
    sock.setblocking(False)
    return sock


def _multicast_socket(ip: str, port: int) -> socket.socket:
    sock = _udp_socket(port)
    sock.setsockopt(
        socket.IPPROTO_IP,
        socket.IP_ADD_MEMBERSHIP,
        struct.pack("4s4s", socket.inet_aton(MULTICAST_GROUP), socket.inet_aton(ip)),
    )
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
    return sock


def parse_beacon(data: bytes) -> dict[str, Any] | None:
    """Return uuid, name, ports and addresses from a beacon, or None."""
    try:
        beacon = json.loads(data.decode("utf-8"))
        info = beacon["data"]
        return {
            "uuid": str(info["node"]["uuid"]),
            "name": str(beacon.get("name", "")),
            "mesh_port": int(info["port"]),
            "companion_port": int(info["companionPort"]),
            "addresses": list(info["node"].get("addresses") or []),
        }
    except (ValueError, KeyError, TypeError):
        return None


async def discover(
    ip: str, timeout: float = 3.0, port: int = BEACON_PORT
) -> list[dict]:
    """Listen for beacons for `timeout` seconds and return the nodes heard."""
    found: dict[str, dict[str, Any]] = {}

    def heard(data: bytes, addr: tuple[str, int]) -> None:
        if (info := parse_beacon(data)) is not None:
            info["ip"] = addr[0]
            found[info["uuid"]] = info

    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: _Udp(heard), sock=_multicast_socket(ip, port)
    )
    try:
        await asyncio.sleep(timeout)
    finally:
        transport.close()
    return sorted(found.values(), key=lambda n: n["name"])


class MeshHost:
    """Runs a set of rooms and the mesh plumbing they share."""

    def __init__(
        self, cfg: HostConfig, listener: Listener | None = None, log_hook: Any = None
    ) -> None:
        self.cfg = cfg
        self.listener = listener
        self.log_hook = log_hook
        self.rooms: dict[str, Room] = {}
        self.peers: dict[str, Peer] = {}
        self.groups: dict[str, list[str]] = {}  # source uuid -> members, source first
        self._group_touched: dict[str, float] = {}
        self.events: deque[dict[str, Any]] = deque(maxlen=200)
        self.unknown: deque[dict[str, Any]] = deque(maxlen=50)
        self.rev = 0
        self._ev = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()
        self._transports: list[asyncio.BaseTransport] = []
        self._subscriptions: dict[tuple[str, int], asyncio.Task] = {}
        self._beacon_seen: dict[str, str] = {}
        self._gdm_counts: dict[tuple[str, str], int] = {}
        self._alive: dict[str, bool] = {}
        self._beacon_transport: asyncio.DatagramTransport | None = None
        self._gdm_transport: asyncio.DatagramTransport | None = None
        self.started = False

    # ------------------------------------------------------------------ logging
    def log(self, kind: str, level: int = logging.DEBUG, **fields: Any) -> None:
        rec = redact(
            {
                "ts": datetime.datetime.now()
                .astimezone()
                .isoformat(timespec="milliseconds"),
                "kind": kind,
                **fields,
            }
        )
        self.events.append(rec)
        if _LOGGER.isEnabledFor(level):
            _LOGGER.log(
                level,
                "%s %s",
                kind,
                json.dumps(
                    {k: v for k, v in rec.items() if k not in ("ts", "kind")},
                    default=str,
                )[:1500],
            )
        if self.log_hook is not None:
            self.log_hook(rec)

    def note_unknown(self, what: str, **fields: Any) -> None:
        """Record something the protocol notes do not cover."""
        self.log(f"UNKNOWN_{what.upper()}", logging.INFO, **fields)
        self.unknown.append(self.events[-1])

    # ------------------------------------------------------------------ rooms
    def add_room(self, config: RoomConfig) -> Room:
        """Add a room; call before start()."""
        return self.add(Room(self, config))

    def add[RoomT: Room](self, room: RoomT) -> RoomT:
        """Add a room of any kind; call before start()."""
        if self.started:
            raise RuntimeError("add rooms before starting the host")
        self.rooms[room.uuid] = room
        return room

    def allowed(self, ip: str) -> bool:
        """Return whether an address may talk to the rooms and be answered."""
        if ip == self.cfg.ip:
            return True
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(addr in net for net in self.cfg.allowed)

    def changed(self, why: str) -> None:
        """Wake long polls and event streams."""
        self.rev += 1
        event, self._ev = self._ev, asyncio.Event()
        event.set()

    async def wait_change(self, timeout: float) -> bool:
        event = self._ev
        try:
            await asyncio.wait_for(event.wait(), timeout)
        except TimeoutError:
            return False
        return True

    def emit(self, name: str, *args: Any) -> None:
        handler = getattr(self.listener, name, None)
        if handler is None:
            return
        try:
            handler(*args)
        except Exception:
            _LOGGER.exception("Listener %s failed", name)

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        """Open every socket; raises OSError if a room's ports are taken."""
        self.started = True
        loop = asyncio.get_running_loop()
        try:
            for room in self.rooms.values():
                await room.start()
            if self.cfg.enable_gdm:
                try:
                    self._gdm_transport, _ = await loop.create_datagram_endpoint(
                        lambda: _Udp(self._gdm_rx), sock=_udp_socket(self.cfg.gdm_port)
                    )
                    self._transports.append(self._gdm_transport)
                except OSError as err:
                    self.log(
                        "gdm_bind_failed",
                        logging.WARNING,
                        port=self.cfg.gdm_port,
                        error=repr(err),
                    )
            if self.cfg.enable_beacon:
                self._beacon_transport, _ = await loop.create_datagram_endpoint(
                    lambda: _Udp(self._beacon_rx),
                    sock=_multicast_socket(self.cfg.ip, self.cfg.beacon_port),
                )
                self._transports.append(self._beacon_transport)
                self._spawn(self._beacon_loop())
        except OSError:
            await self.stop()
            raise
        self._spawn(self._dial_loop())
        self._spawn(self._subscription_loop())
        self.log("host_started", logging.DEBUG, ip=self.cfg.ip, rooms=len(self.rooms))

    async def stop(self) -> None:
        """Close everything before the event loop goes away."""
        for task in list(self._subscriptions.values()):
            task.cancel()
        for task in list(self._tasks):
            task.cancel()
        for transport in self._transports:
            transport.close()
        for room in self.rooms.values():
            await room.stop()
        await asyncio.gather(
            *self._tasks, *self._subscriptions.values(), return_exceptions=True
        )
        self._subscriptions.clear()
        self.log("host_stopped")

    def _spawn(self, coro: Any) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # ------------------------------------------------------------------ peers
    def peer(self, uuid: str) -> Peer:
        return self.peers.setdefault(uuid, Peer(uuid))

    def peer_alive(self, peer: Peer) -> bool:
        if time.monotonic() - peer.last_beacon < PEER_TIMEOUT:
            return True
        return any(
            c.remote_uuid == peer.uuid for r in self.rooms.values() for c in r.conns
        )

    def live_peers(self) -> list[Peer]:
        return [p for p in self.peers.values() if self.peer_alive(p)]

    def peer_connected(self, uuid: str, ip: str) -> None:
        peer = self.peer(uuid)
        peer.ip = peer.ip or ip

    def peer_node_state(self, uuid: Any, data: dict[str, Any]) -> None:
        if not isinstance(uuid, str) or uuid in self.rooms:
            return
        peer = self.peer(uuid)
        if isinstance(data.get("source"), str):
            peer.state_source = data["source"]
        volume = data.get("volume")
        if isinstance(volume, (int, float)) and peer.volume != volume:
            peer.volume = int(volume)
            self.changed("peer_volume")

    def mesh_update_data(self) -> list[dict[str, Any]]:
        """List the live peers, never the rooms themselves.

        A node never lists itself. Sibling rooms are left out too: MeshUpdate
        addresses carry no port, so a peer would dial them all on the default
        port, which belongs to one room (seen on 1.1.0). Peers learn each room,
        with its port, from its beacon.
        """
        return [
            {"addresses": p.addresses, "name": p.name, "uuid": p.uuid}
            for p in self.live_peers()
            if p.addresses
        ]

    def players_for(self, room: Room) -> list[dict[str, Any]]:
        out = [payloads.player_entry(room, self.cfg)]
        out += [
            payloads.player_entry(r, self.cfg)
            for r in self.rooms.values()
            if r is not room and r.available
        ]
        out += [p.player for p in self.listed_peers() if p.player]
        return out

    def routes_for(self, room: Room) -> list[dict[str, Any]]:
        out = [payloads.route_entry(room)]
        out += [
            payloads.route_entry(r)
            for r in self.rooms.values()
            if r is not room and r.available
        ]
        out += [p.route for p in self.listed_peers() if p.route]
        return out

    def is_upstream(self, peer: Peer) -> bool:
        """Return whether one of our rooms plays through this peer."""
        for room in self.rooms.values():
            upstream = room.config.upstream
            if upstream is not None and (
                peer.uuid == upstream.uuid
                or (not upstream.uuid and peer.ip and peer.ip == upstream.ip)
            ):
                return True
        return False

    def listed_peers(self) -> list[Peer]:
        """Return the peers to show Plexamp, leaving out the nodes we play through.

        Our room stands in for such a node; listing both would show the same
        speaker twice, and casting to the node directly turns its own master
        volume, which quiets every grouped speaker.
        """
        return [p for p in self.live_peers() if not self.is_upstream(p)]

    # ------------------------------------------------------------------ groups
    def group_sinks(self, source: str) -> list[str]:
        """Return the members of the group led by `source`, source first."""
        members = [m for m in self.groups.get(source, []) if m != source]
        return [source, *members]

    def may_lead(self, uuid: str) -> bool:
        """Return whether one of our rooms may lead a group: it plays through a node."""
        room = self.rooms.get(uuid)
        return room is not None and (
            self.cfg.allow_sources or room.config.upstream is not None
        )

    def apply_sinks(self, source: Any, sinks: list[Any], via: str, origin: str) -> bool:
        """Apply a SetSinksForSource from the mesh, Plexamp, or a room itself."""
        if not isinstance(source, str) or not source:
            return False
        sinks = [s for s in sinks if isinstance(s, str)]
        if source in self.rooms and not self.may_lead(source):
            # A room has no audio to share, so it must not lead (v1, no casting).
            self.log(
                "refused_room_as_source",
                logging.WARNING,
                source=source,
                sinks=sinks,
                via=via,
            )
            return False
        self.groups[source] = [source, *[s for s in sinks if s != source]]
        self._group_touched[source] = time.monotonic()
        self.log("sinks_for_source", source=source, sinks=sinks, via=via, origin=origin)
        for room in self.rooms.values():
            if room.uuid == source:
                continue
            if origin != "local":
                room.drop_pending(source)
            if room.uuid in sinks:
                room.set_membership(source, origin)
            elif room.membership == source:
                room.set_membership(None, origin)
        self.changed("sinks")
        return True

    def _on_peer_routes(self, routes: list[Any]) -> None:
        """Reconcile with a peer's own view of who plays whose source."""
        now = time.monotonic()
        by_source: dict[str, list[str]] = {}
        for route in routes:
            if not isinstance(route, dict):
                continue
            player, source = route.get("playerUuid"), route.get("sourceUuid")
            if not isinstance(player, str) or not isinstance(source, str):
                continue
            by_source.setdefault(source, []).append(player)
            if player not in self.rooms and player in self.peers:
                self.peers[player].route = route
        for source, members in by_source.items():
            if now - self._group_touched.get(source, float("-inf")) >= RECONCILE_GRACE:
                self.groups[source] = [source, *[m for m in members if m != source]]
        for route in routes:
            if not isinstance(route, dict) or route.get("playerUuid") not in self.rooms:
                continue
            room = self.rooms[route["playerUuid"]]
            if now - room.membership_changed_at < RECONCILE_GRACE:
                continue
            source = route.get("sourceUuid")
            if isinstance(source, str) and (
                source in self.peers or source == room.uuid or self.may_lead(source)
            ):
                room.set_membership(source, "reconcile")

    def _on_peer_players(self, ip: str, players: list[Any]) -> None:
        changed = False
        for entry in players:
            if not isinstance(entry, dict) or not isinstance(entry.get("uuid"), str):
                continue
            uuid = entry["uuid"]
            if uuid in self.rooms:
                continue
            peer = self.peer(uuid)
            peer.ip = peer.ip or str(entry.get("address") or ip)
            if peer.player != entry:
                peer.player = entry
                changed = True
            volume = entry.get("volume")
            if isinstance(volume, (int, float)):
                peer.volume = int(volume)
        if changed:
            self.changed("peer_players")

    # ------------------------------------------------------------------ discovery
    async def _beacon_loop(self) -> None:
        while True:
            for room in self.rooms.values():
                if room.available and self._beacon_transport is not None:
                    data = json.dumps(
                        payloads.beacon(room, self.cfg), separators=(",", ":")
                    )
                    self._beacon_transport.sendto(
                        data.encode(), (MULTICAST_GROUP, self.cfg.beacon_port)
                    )
            await asyncio.sleep(BEACON_INTERVAL)

    def _beacon_rx(self, data: bytes, addr: tuple[str, int]) -> None:
        info = parse_beacon(data)
        if info is None:
            self.log("beacon_unparsed", ip=addr[0], hex=data[:256].hex())
            return
        if info["uuid"] in self.rooms:
            return
        peer = self.peer(info["uuid"])
        peer.name, peer.ip = info["name"], addr[0]
        peer.mesh_port, peer.companion_port = info["mesh_port"], info["companion_port"]
        peer.addresses = info["addresses"]
        peer.last_beacon = time.monotonic()
        signature = json.dumps(info, sort_keys=True)
        if self._beacon_seen.get(peer.uuid) != signature:
            self._beacon_seen[peer.uuid] = signature
            self.log("beacon", ip=addr[0], allowed=self.allowed(addr[0]), node=info)

    def _gdm_rx(self, data: bytes, addr: tuple[str, int]) -> None:
        first = data.decode("utf-8", "replace").split("\r\n", 1)[0]
        ok = self.allowed(addr[0])
        key = (addr[0], first)
        self._gdm_counts[key] = self._gdm_counts.get(key, 0) + 1
        if self._gdm_counts[key] == 1:
            self.log("gdm_first", ip=addr[0], first_line=first, allowed=ok)
        if not (first.startswith("M-SEARCH") and ok and self._gdm_transport):
            return
        for room in self.rooms.values():
            if room.available:
                self._gdm_transport.sendto(payloads.gdm_reply(room, self.cfg), addr)

    # ------------------------------------------------------------------ loops
    def _dial_targets(self) -> set[tuple[str, int]]:
        targets = {(ip, port) for ip, port, _ in self.cfg.static_peers}
        for peer in self.live_peers():
            if peer.ip and peer.mesh_port and self.allowed(peer.ip):
                targets.add((peer.ip, peer.mesh_port))
        own = {(self.cfg.ip, r.config.mesh_port) for r in self.rooms.values()}
        return targets - own

    async def _dial_loop(self) -> None:
        while True:
            for peer in list(self.peers.values()):
                alive = self.peer_alive(peer)
                if self._alive.get(peer.uuid) != alive:
                    self._alive[peer.uuid] = alive
                    self.log(
                        "peer_found" if alive else "peer_lost",
                        logging.DEBUG,
                        uuid=peer.uuid,
                        name=peer.name,
                    )
                    self.changed("peer_alive")
            targets = self._dial_targets()
            for room in self.rooms.values():
                if not room.available:
                    continue
                for ip, port in targets:
                    if not room.has_route_to(ip, port):
                        room.dial(ip, port)
            await asyncio.sleep(DIAL_INTERVAL)

    async def _subscription_loop(self) -> None:
        while True:
            wanted = {(ip, cport) for ip, _, cport in self.cfg.static_peers}
            for peer in self.live_peers():
                if peer.ip and peer.companion_port and self.allowed(peer.ip):
                    wanted.add((peer.ip, peer.companion_port))
            wanted -= {
                (self.cfg.ip, r.config.companion_port) for r in self.rooms.values()
            }
            for key, task in list(self._subscriptions.items()):
                if key not in wanted:
                    task.cancel()
                    del self._subscriptions[key]
            for key in wanted:
                task = self._subscriptions.get(key)
                if task is None or task.done():
                    self._subscriptions[key] = asyncio.create_task(
                        self._subscribe(*key)
                    )
            await asyncio.sleep(DIAL_INTERVAL)

    async def _subscribe(self, ip: str, port: int) -> None:
        """Follow a peer's mesh stream: its players and routes are the truth."""
        writer = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, port), 5
            )
            writer.write(
                (
                    f"GET {MESH_STREAM}?includeSinks=upnp,sonos HTTP/1.1\r\n"
                    f"Host: {ip}:{port}\r\nAccept: text/event-stream\r\n\r\n"
                ).encode()
            )
            await writer.drain()
            _start, headers, raw = await asyncio.wait_for(read_http_head(reader), 5)
            self.log("peer_stream_open", ip=ip, port=port, head=raw)
            chunked = "chunked" in headers.get("transfer-encoding", "").lower()
            buffer = ""
            while True:
                if chunked:
                    size = int((await reader.readline()).strip() or b"0", 16)
                    if size == 0:
                        break
                    data = await reader.readexactly(size)
                    await reader.readexactly(2)
                else:
                    data = await reader.readline()
                    if not data:
                        break
                buffer += data.decode("utf-8", "replace")
                while "\n\n" in buffer:
                    block, buffer = buffer.split("\n\n", 1)
                    self._peer_event(ip, block)
        except STREAM_ERRORS as err:
            self.log("peer_stream_closed", ip=ip, port=port, error=repr(err))
        finally:
            if writer is not None:
                writer.transport.abort()
        await asyncio.sleep(10)

    def _peer_event(self, ip: str, block: str) -> None:
        event, data = "", ""
        for line in block.splitlines():
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
        if event == "ping" or not data:
            return
        try:
            obj = json.loads(data)
        except ValueError:
            self.log("peer_event_unparsed", ip=ip, event=event, data=data[:500])
            return
        self.log("peer_event", ip=ip, event=event, data=obj)
        if event == "players" and isinstance(obj, list):
            self._on_peer_players(ip, obj)
        elif event == "routes" and isinstance(obj, list):
            self._on_peer_routes(obj)

    # ------------------------------------------------------------------ diagnostics
    def diagnostics(self) -> dict[str, Any]:
        """Return a snapshot for Home Assistant diagnostics (redact addresses there)."""
        return {
            "ip": self.cfg.ip,
            "allowed": [str(n) for n in self.cfg.allowed],
            "rooms": [
                {
                    "name": r.name,
                    "uuid": r.uuid,
                    "mesh_port": r.config.mesh_port,
                    "companion_port": r.config.companion_port,
                    "available": r.available,
                    "membership": r.membership,
                    "volume": r.volume,
                    "connections": sorted(c.label() for c in r.conns),
                }
                for r in self.rooms.values()
            ],
            "peers": [
                {
                    "uuid": p.uuid,
                    "name": p.name,
                    "ip": p.ip,
                    "alive": self.peer_alive(p),
                    "mesh_port": p.mesh_port,
                    "companion_port": p.companion_port,
                }
                for p in self.peers.values()
            ],
            "groups": self.groups,
            "unknown": list(self.unknown),
            "recent_events": list(self.events)[-50:],
        }
