"""One virtual room: its mesh WebSockets (both directions) and Companion HTTP."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import email.utils
import json
import logging
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from . import payloads, proxy
from .const import (
    MESH_STREAM,
    MESH_UPDATE_INTERVAL,
    PING_INTERVAL,
    SSE_PING_INTERVAL,
    SSE_SNAPSHOT_INTERVAL,
    STATE_STREAM,
)
from .ws import (
    OP_BIN,
    OP_CLOSE,
    OP_PING,
    OP_PONG,
    OP_TEXT,
    STREAM_ERRORS,
    WebSocket,
    client_connect,
    read_http_head,
    server_handshake,
)

if TYPE_CHECKING:
    from .host import MeshHost

KNOWN_METHODS = {
    "Hello",
    "SetNodeState",
    "SetState",
    "MeshUpdate",
    "SetSinksForSource",
    "SetSinkVolume",
}
IGNORED_PLAYBACK = {
    "playMedia",
    "createPlayQueue",
    "refreshPlayQueue",
    "play",
    "pause",
    "stop",
    "skipNext",
    "skipPrevious",
    "skipTo",
    "seekTo",
    "stepForward",
    "stepBack",
    "setParameters",
    "setStreams",
}
CORS = (
    "Access-Control-Allow-Origin: *\r\n"
    "Access-Control-Allow-Methods: POST, GET, OPTIONS, DELETE, PUT, HEAD\r\n"
    "Access-Control-Allow-Headers: *\r\n"
    "Access-Control-Allow-Private-Network: true\r\n"
    "Access-Control-Max-Age: 1209600\r\n"
)


@dataclass
class RoomConfig:
    """Stable identity and ports of a room; keep them between runs."""

    name: str
    uuid: str
    machine_id: str
    mesh_port: int
    companion_port: int
    # A real node to pass playback to; the room then plays through it.
    upstream: proxy.Upstream | None = None


def split_json(text: str) -> list[Any]:
    """Split a frame that may carry several JSON objects back to back."""
    dec, i, out = json.JSONDecoder(), 0, []
    while i < len(text):
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            break
        obj, i = dec.raw_decode(text, i)
        out.append(obj)
    return out


class MeshConn:
    """A mesh WebSocket between one room and one peer."""

    def __init__(self, room: Room, ws: WebSocket, direction: str, ip: str, port: int):
        self.room, self.ws = room, ws
        self.direction, self.ip, self.port = direction, ip, port
        self.remote_uuid: str | None = None
        self.counts: dict[str, int] = {}

    def label(self) -> str:
        return f"{self.direction}:{self.ip}:{self.port}"

    async def send(self, obj: dict[str, Any]) -> None:
        await self.ws.send_text(json.dumps(obj, separators=(",", ":")))
        self.room.log("ws_out", conn=self.label(), msg=obj)

    async def send_method(self, method: str, data: Any) -> None:
        await self.send(payloads.envelope(self.room.uuid, method, data))

    # Observed on 1.1.0: the dialing side sends Hello + SetNodeState, then a bare ping
    # every 15 s; the accepting side sends SetState + MeshUpdate, then MeshUpdate
    # every 5 s.
    async def greet(self) -> None:
        cfg = self.room.host.cfg
        if self.direction == "out":
            await self.send_method("Hello", payloads.hello(cfg))
            await self.send_method("SetNodeState", payloads.node_state(self.room, cfg))
            await self.room.flush_pending(self)
        else:
            await self.send_method("SetState", payloads.node_state(self.room, cfg))
            await self.send_method("MeshUpdate", self.room.host.mesh_update_data())

    async def _periodic(self) -> None:
        while True:
            if self.direction == "out":
                await asyncio.sleep(PING_INTERVAL)
                await self.send({"data": "ping"})
            else:
                await asyncio.sleep(MESH_UPDATE_INTERVAL)
                await self.send_method("MeshUpdate", self.room.host.mesh_update_data())

    async def run(self) -> None:
        self.room.conns.add(self)
        periodic = None
        try:
            await self.greet()
            periodic = asyncio.create_task(self._periodic())
            while True:
                op, data = await self.ws.recv()
                if op == OP_TEXT:
                    text = data.decode("utf-8", "replace")
                    try:
                        objs = split_json(text)
                    except ValueError:
                        self.room.log(
                            "ws_in_unparsed",
                            logging.INFO,
                            conn=self.label(),
                            text=text[:2000],
                        )
                        continue
                    for obj in objs:
                        if isinstance(obj, dict):
                            await self.handle(obj)
                elif op == OP_BIN:
                    self.room.log(
                        "ws_in_binary",
                        logging.INFO,
                        conn=self.label(),
                        hex=data[:512].hex(),
                        length=len(data),
                    )
                elif op == OP_PING:
                    await self.ws.send(OP_PONG, data)
                elif op == OP_PONG:
                    pass
                elif op == OP_CLOSE:
                    break
        except (asyncio.IncompleteReadError, ConnectionError, OSError) as err:
            self.room.log("ws_disconnect", conn=self.label(), error=repr(err))
        finally:
            if periodic:
                periodic.cancel()
            self.room.conns.discard(self)
            await self.ws.close()
            self.room.log(
                "ws_closed",
                conn=self.label(),
                remote_uuid=self.remote_uuid,
                counts=self.counts,
            )
            self.room.host.changed("conn_closed")

    async def handle(self, obj: dict[str, Any]) -> None:
        room, host = self.room, self.room.host
        method = obj.get("method")
        key = method or ("ping" if obj.get("data") == "ping" else "<none>")
        self.counts[key] = self.counts.get(key, 0) + 1
        room.log("ws_in", conn=self.label(), msg=obj)
        src = obj.get("source")
        if (
            isinstance(src, str)
            and src != room.uuid
            and src not in host.rooms
            and self.remote_uuid != src
        ):
            self.remote_uuid = src
            host.peer_connected(src, self.ip)
        data = obj.get("data")
        if key == "ping":
            return
        if method not in KNOWN_METHODS:
            host.note_unknown("method", conn=f"{room.name}/{self.label()}", msg=obj)
            return
        if method in ("SetNodeState", "SetState") and isinstance(data, dict):
            host.peer_node_state(src, data)
        elif method == "SetSinksForSource" and isinstance(data, dict):
            host.apply_sinks(
                data.get("source"),
                data.get("sinks") or [],
                via=f"ws:{room.name}/{self.label()}",
                origin="remote",
            )
        elif (
            method == "SetSinkVolume"
            and isinstance(data, dict)
            and "volume" in data
            # The target sink is implied by the connection: this room.
            and room.set_volume_from(data["volume"], origin="remote")
        ):
            await room.broadcast("SetNodeState", payloads.node_state(room, host.cfg))


class Room:
    """A virtual Caldera node that Plexamp and real nodes can group with."""

    def __init__(self, host: MeshHost, config: RoomConfig):
        self.host, self.config = host, config
        self.uuid, self.name, self.machine_id = (
            config.uuid,
            config.name,
            config.machine_id,
        )
        self.volume = 100
        self.membership: str | None = None  # source uuid of the group, None if alone
        self.membership_changed_at = float("-inf")  # monotonic
        self.available = True
        self.conns: set[MeshConn] = set()
        self._servers: list[asyncio.AbstractServer] = []
        self._writers: set[asyncio.StreamWriter] = set()
        self._tasks: set[asyncio.Task] = set()
        self._dialing: set[tuple[str, int]] = set()
        self._pending: tuple[str, list[str]] | None = None

    @property
    def route_source(self) -> str:
        return self.membership or self.uuid

    def log(self, kind: str, level: int = logging.DEBUG, **fields: Any) -> None:
        self.host.log(kind, level, room=self.name, **fields)

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        ip = self.host.cfg.ip
        self._servers.append(
            await asyncio.start_server(
                self._accept_mesh, host=ip, port=self.config.mesh_port
            )
        )
        self._servers.append(
            await asyncio.start_server(
                self._accept_http, host=ip, port=self.config.companion_port
            )
        )
        self.log(
            "listening",
            mesh_port=self.config.mesh_port,
            companion_port=self.config.companion_port,
        )

    async def stop(self) -> None:
        for server in self._servers:
            server.close()
        for conn in list(self.conns):
            await conn.ws.close()
            conn.ws.writer.transport.abort()
        for writer in list(self._writers):
            writer.transport.abort()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def _track_current(self) -> None:
        """Track a connection handler task, so stop() can cancel it."""
        if (task := asyncio.current_task()) is not None:
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def _spawn(self, coro: Any) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # ------------------------------------------------------------------ public API
    async def set_volume(self, volume: int) -> None:
        """Change the room's volume from the application side (e.g. Home Assistant)."""
        if self.set_volume_from(volume, origin="local"):
            await self.broadcast(
                "SetNodeState", payloads.node_state(self, self.host.cfg)
            )

    async def join(self, source: str) -> None:
        """Ask to join the group led by `source` (proven on 1.1.0, experiment J)."""
        sinks = [s for s in self.host.group_sinks(source) if s != self.uuid] + [
            self.uuid
        ]
        await self._announce(source, sinks)

    async def leave(self) -> None:
        """Leave the current group (proven against 1.1.0, experiment H)."""
        source = self.membership
        if source is None:
            return
        sinks = [s for s in self.host.group_sinks(source) if s != self.uuid]
        await self._announce(source, sinks)

    async def set_available(self, available: bool) -> None:
        """Hide the room from the mesh (no beacons, no GDM, connections closed)."""
        if available == self.available:
            return
        self.available = available
        self.log("available", logging.INFO, available=available)
        if not available:
            for conn in list(self.conns):
                await conn.ws.close()
        self.host.changed("available")

    # ------------------------------------------------------------------ state
    def set_volume_from(self, volume: Any, origin: str) -> bool:
        try:
            value = max(0, min(100, round(float(volume))))
        except (TypeError, ValueError):
            return False
        if value == self.volume:
            return False
        self.volume = value
        self.log("volume", logging.DEBUG, volume=value, origin=origin)
        self.host.changed("volume")
        if origin != "local":
            self.host.emit("on_volume", self, value)
        return True

    def set_membership(self, source: str | None, origin: str) -> bool:
        if source == self.uuid:
            source = None
        if source == self.membership:
            return False
        self.membership = source
        self.membership_changed_at = time.monotonic()
        self.log("membership", logging.DEBUG, source=source, origin=origin)
        self.host.changed("membership")
        if origin != "local":
            # Report the new route, as a sink does: the node builds its routes
            # (which Plexamp shows) from what each sink reports. A local change
            # is reported by _announce.
            if self.conns:
                self._spawn(
                    self.broadcast(
                        "SetNodeState", payloads.node_state(self, self.host.cfg)
                    )
                )
            self.host.emit("on_membership", self, source)
        return True

    async def _announce(self, source: str, sinks: list[str]) -> None:
        self.host.apply_sinks(source, sinks, via=f"local:{self.name}", origin="local")
        if not self.conns:
            # Not connected yet: send it once a connection to a peer is up.
            self._pending = (source, sinks)
            return
        self._pending = None
        await self.broadcast("SetSinksForSource", {"sinks": sinks, "source": source})
        await self.broadcast("SetNodeState", payloads.node_state(self, self.host.cfg))

    async def flush_pending(self, conn: MeshConn) -> None:
        if self._pending is None:
            return
        source, sinks = self._pending
        self._pending = None
        await conn.send_method("SetSinksForSource", {"sinks": sinks, "source": source})

    def drop_pending(self, source: str) -> None:
        if self._pending and self._pending[0] == source:
            self._pending = None

    # ------------------------------------------------------------------ mesh
    def _one_per_peer(self) -> list[MeshConn]:
        best: dict[Any, MeshConn] = {}
        for conn in sorted(self.conns, key=lambda c: c.direction != "out"):
            best.setdefault(conn.remote_uuid or id(conn), conn)
        return list(best.values())

    async def broadcast(self, method: str, data: Any) -> None:
        for conn in self._one_per_peer():
            try:
                await conn.send_method(method, data)
            except (ConnectionError, OSError) as err:
                self.log("ws_send_failed", conn=conn.label(), error=repr(err))

    def conn_for(self, uuid: str) -> MeshConn | None:
        conns = sorted(
            (c for c in self.conns if c.remote_uuid == uuid),
            key=lambda c: c.direction != "out",
        )
        return conns[0] if conns else None

    def has_route_to(self, ip: str, port: int) -> bool:
        return (ip, port) in self._dialing or any(
            c.direction == "out" and (c.ip, c.port) == (ip, port) for c in self.conns
        )

    def dial(self, ip: str, port: int) -> None:
        self._dialing.add((ip, port))
        self._spawn(self._dial(ip, port))

    async def _dial(self, ip: str, port: int) -> None:
        try:
            ws, _req, resp = await client_connect(ip, port)
            self.log("ws_connect", direction="out", ip=ip, port=port, response=resp)
            await MeshConn(self, ws, "out", ip, port).run()
        except (TimeoutError, OSError, ConnectionError) as err:
            self.log("ws_connect_failed", ip=ip, port=port, error=repr(err))
            await asyncio.sleep(10)
        finally:
            self._dialing.discard((ip, port))

    async def _accept_mesh(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._track_current()
        ip, port = writer.get_extra_info("peername")[:2]
        try:
            start, headers, raw = await asyncio.wait_for(read_http_head(reader), 10)
        except STREAM_ERRORS as err:
            self.log("ws_accept_error", ip=ip, error=repr(err))
            writer.close()
            return
        self.log("ws_upgrade_request", ip=ip, port=port, head=raw)
        if not self.host.allowed(ip) or not self.available:
            self.log("rejected", service="mesh", ip=ip, available=self.available)
            writer.close()
            return
        if headers.get("upgrade", "").lower() != "websocket":
            self.host.note_unknown("mesh_route", room=self.name, ip=ip, start=start)
            writer.write(
                b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n"
                b"uWebSockets: 20\r\n\r\n"
            )
            await writer.drain()
            writer.close()
            return
        resp = await server_handshake(writer, headers)
        self.log("ws_connect", direction="in", ip=ip, port=port, response=resp)
        await MeshConn(
            self, WebSocket(reader, writer, mask=False), "in", ip, port
        ).run()

    # ------------------------------------------------------------------ Companion HTTP
    async def _write(
        self,
        writer: asyncio.StreamWriter,
        status: str,
        body: bytes = b"",
        ctype: str | None = None,
    ) -> None:
        head = f"HTTP/1.1 {status}\r\n"
        if ctype:
            head += f"Content-Type: {ctype}\r\n"
        head += (
            CORS + f"Date: {email.utils.formatdate(usegmt=True)}\r\nuWebSockets: 20\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
        )
        writer.write(head.encode() + body)
        await writer.drain()

    async def _accept_http(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._track_current()
        ip = writer.get_extra_info("peername")[0]
        if not self.host.allowed(ip):
            self.log("rejected", service="companion", ip=ip)
            writer.close()
            return
        self._writers.add(writer)
        try:
            while True:
                try:
                    start, headers, _raw = await read_http_head(reader)
                except (
                    asyncio.IncompleteReadError,
                    asyncio.LimitOverrunError,
                    ValueError,
                ):
                    break
                length = int(headers.get("content-length", "0") or 0)
                body = await reader.readexactly(length) if length else b""
                method, target = ([*start.split(" "), "", ""])[:2]
                url = urlsplit(target)
                query = dict(parse_qsl(url.query, keep_blank_values=True))
                self.log(
                    "http_in",
                    ip=ip,
                    method=method,
                    path=url.path,
                    query=query,
                    headers={
                        k: v
                        for k, v in headers.items()
                        if k.startswith("x-plex") or k in ("user-agent", "host")
                    },
                    body=body[:2000].decode("utf-8", "replace"),
                )
                if not await self._route(
                    writer, ip, method, url.path, query, headers, target
                ):
                    break
        except (ConnectionError, OSError) as err:
            self.log("http_disconnect", ip=ip, error=repr(err))
        finally:
            self._writers.discard(writer)
            writer.close()

    async def _route(
        self,
        writer: asyncio.StreamWriter,
        ip: str,
        method: str,
        path: str,
        query: dict[str, str],
        headers: dict[str, str] | None = None,
        target: str = "",
    ) -> bool:
        host = self.host
        if self.config.upstream is not None and await self._pass_through(
            writer, path, query, headers or {}, target
        ):
            return True
        if method == "OPTIONS":
            await self._write(writer, "200 OK")
        elif path == "/resources":
            await self._write(
                writer,
                "200 OK",
                payloads.resources_xml(self, host.cfg).encode(),
                "text/xml",
            )
        elif path == "/player/timeline/poll":
            if query.get("wait") == "1":
                await host.wait_change(5.0)
            xml = payloads.timeline_xml(self, query.get("commandID", "0"))
            await self._write(writer, "200 OK", xml.encode(), "text/xml")
        elif path in ("/player/timeline/subscribe", "/player/timeline/unsubscribe"):
            await self._write(writer, "200 OK")
        elif path == "/player/playback/setSinksForSource":
            sinks = [s for s in query.get("sinks", "").split(",") if s]
            host.apply_sinks(
                query.get("source", ""), sinks, via=f"http:{ip}", origin="remote"
            )
            await self._write(writer, "200 OK")
        elif path == "/player/playback/setSinkVolume":
            await self._sink_volume(query)
            await self._write(writer, "200 OK")
        elif (
            path.startswith("/player/playback/")
            and path.rsplit("/", 1)[-1] in IGNORED_PLAYBACK
        ):
            # Casting to a room is not supported (v1): acknowledge and ignore.
            self.log("playback_ignored", logging.INFO, route=path)
            await self._write(writer, "200 OK")
        elif path in (STATE_STREAM, MESH_STREAM):
            await self._event_stream(writer, ip, mesh=path == MESH_STREAM)
            return False
        else:
            host.note_unknown(
                "http_route",
                room=self.name,
                ip=ip,
                method=method,
                path=path,
                query=query,
            )
            await self._write(writer, "404 Not Found")
        return True

    def upstream_player(self) -> dict[str, Any] | None:
        """Return the upstream's own `players` entry, if it is known."""
        upstream = self.config.upstream
        if upstream is None:
            return None
        if upstream.uuid:
            peer = self.host.peers.get(upstream.uuid)
            alive = peer is not None and peer in self.host.live_peers()
            return peer.player if alive and peer is not None else None
        for peer in self.host.live_peers():
            if (
                peer.ip == upstream.ip
                and peer.player
                and (peer.companion_port in (None, upstream.companion_port))
            ):
                return peer.player
        return None

    async def _pass_through(
        self,
        writer: asyncio.StreamWriter,
        path: str,
        query: dict[str, str],
        headers: dict[str, str],
        target: str,
    ) -> bool:
        """Handle a playback request through the upstream; False if not one."""
        upstream = self.config.upstream
        assert upstream is not None
        if path in (
            "/player/playback/setSinksForSource",
            "/player/playback/setSinkVolume",
        ) or not path.startswith(("/player/playback/", "/player/timeline/")):
            return False
        if path == "/player/playback/setParameters" and proxy.VOLUME_PARAM in query:
            # The room's volume is its speaker's, not the upstream's.
            if self.set_volume_from(query[proxy.VOLUME_PARAM], origin="remote"):
                await self.broadcast(
                    "SetNodeState", payloads.node_state(self, self.host.cfg)
                )
            rest = {
                k: v
                for k, v in query.items()
                if k not in (proxy.VOLUME_PARAM, "commandID", "type")
            }
            if not rest:
                self.log("proxy_volume", volume=query[proxy.VOLUME_PARAM])
                await self._write(writer, "200 OK")
                return True
            query = {k: v for k, v in query.items() if k != proxy.VOLUME_PARAM}
            target = path + "?" + urlencode(query)
        if upstream.uuid and (peer := self.host.peers.get(upstream.uuid)):
            # Follow the node's address from its beacon.
            if peer.ip:
                upstream.ip = peer.ip
            if peer.companion_port:
                upstream.companion_port = peer.companion_port
        if not upstream.ip:
            self.log("proxy_no_upstream", logging.WARNING, path=path)
            await self._write(writer, "503 Service Unavailable")
            return True
        started = time.monotonic()
        response = await proxy.forward(upstream, target, headers)
        body = response.body
        if path == "/player/timeline/poll":
            body = proxy.own_volume_in_timeline(body, self.volume)
        self.log(
            "proxy",
            path=path,
            query=query,
            status=response.status,
            ms=round((time.monotonic() - started) * 1000),
        )
        await self._write(
            writer, response.status, body, response.headers.get("content-type")
        )
        return True

    async def _sink_volume(self, query: dict[str, str]) -> None:
        sink, volume = query.get("sink", ""), query.get("volume")
        target = self.host.rooms.get(sink) if sink else self
        if target is not None:
            if target.set_volume_from(volume, origin="remote"):
                await target.broadcast(
                    "SetNodeState", payloads.node_state(target, self.host.cfg)
                )
            return
        conn = self.conn_for(sink)
        self.log(
            "forward_sink_volume",
            sink=sink,
            volume=volume,
            conn=conn.label() if conn else None,
        )
        if conn and volume is not None:
            await conn.send_method("SetSinkVolume", {"volume": int(float(volume))})

    async def _event_stream(
        self, writer: asyncio.StreamWriter, ip: str, mesh: bool
    ) -> None:
        host = self.host
        writer.write(
            (
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                "Cache-Control: no-cache\r\n"
                "Connection: keep-alive\r\n"
                + CORS
                + f"Date: {email.utils.formatdate(usegmt=True)}\r\nuWebSockets: 20\r\n"
                "Transfer-Encoding: chunked\r\n\r\n"
            ).encode()
        )

        async def emit(event: str, data: Any) -> None:
            payload = (
                f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"
            )
            raw = payload.encode()
            writer.write(f"{len(raw):x}\r\n".encode() + raw + b"\r\n")
            await writer.drain()

        async def snapshot() -> None:
            if mesh:
                await emit("players", host.players_for(self))
                await emit("routes", host.routes_for(self))
            else:
                await emit("state", payloads.state_event(self, host.cfg))

        stream = "mesh" if mesh else "state"
        self.log("sse_open", ip=ip, stream=stream)
        loop = asyncio.get_running_loop()
        try:
            await snapshot()
            last = loop.time()
            while True:
                changed = await host.wait_change(SSE_PING_INTERVAL)
                if changed or loop.time() - last > SSE_SNAPSHOT_INTERVAL:
                    await snapshot()
                    last = loop.time()
                else:
                    await emit("ping", {})
        except (ConnectionError, OSError) as err:
            self.log("sse_closed", ip=ip, stream=stream, error=repr(err))
