#!/usr/bin/env python3
"""Steps 2 and 3 of issue #1: rooms that play a Plex queue without a Caldera node.

Step 2, grouping with the real node switched off; nothing is played, the audio is
discarded, but Plexamp sees a playing room:
  py -3 dev/player_probe.py --ip 192.168.10.76 --allow 192.168.10.148 --dry-run \
      --room "Probe One" --room "Probe Two"

Step 3, real speakers through Home Assistant:
  set HA_TOKEN=<long-lived token>
  py -3 dev/player_probe.py --ip 192.168.10.76 --allow 192.168.10.148 \
      --ha http://192.168.10.171:8124 \
      --room "Probe Office=media_player.pulse_flex_office" \
      --room "Probe Bathroom=media_player.pulse_flex_bathroom"

Every room can play alone or lead a group. Save what a real node answers while it
plays, with tokens redacted, to compare with our timeline:
  py -3 dev/player_probe.py --capture-timeline 192.168.10.100

Type status or quit. Everything is logged to logs/, without tokens. With --report
the Plex server is told what is played, so it shows up in now playing and history.
"""

from __future__ import annotations

import argparse
import asyncio
from http.client import HTTPException
import ipaddress
import json
import os
import shutil
import tempfile
import time
from typing import Any
import urllib.error
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
import urllib.request
from xml.sax.saxutils import quoteattr

from fake_node import load_identity
from gapless import Log, Track
from playback import (
    REPEAT_ALL,
    HomeAssistant,
    HomeAssistantSpeaker,
    Player,
    SilentSpeaker,
)
from snapjack import HostConfig, MeshHost, RoomConfig
from snapjack.const import CONTROLLABLE
from snapjack.log import JsonlLog, redact_str
from snapjack.proxy import http_get
from snapjack.room import Room
from stream_test import (
    add_stream_arguments,
    check_stream_arguments,
    make_server,
    stdin_lines,
)

DOWNLOAD_ATTEMPTS = 5
# Plex may first send only part of a long queue; ask again after these seconds.
FILL_DELAYS = (3.0, 10.0, 30.0)
REPORT_INTERVAL = 10.0
LOOP_MARGIN = 3000  # ms from a track's ends, to tell a repeat from a seek


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: they would carry the token to another address."""

    def redirect_request(self, *_args: Any) -> None:
        return None


class PlexServer:
    """The Plex server named in a cast request, with the token that came with it.

    The token travels in a header only, so it is in no URL, log or error message.
    """

    def __init__(
        self, query: dict[str, str], client_id: str, name: str, log: Log
    ) -> None:
        self.log = log
        protocol = query.get("protocol", "http")
        address = query.get("address", "")
        if protocol not in ("http", "https") or not address:
            raise ValueError("the cast request names no Plex server")
        self.machine_id = query.get("machineIdentifier", "")
        self.address, self.port = address, query.get("port", "32400")
        self.protocol = protocol
        self._base = f"{protocol}://{address}:{self.port}"
        self._headers = {
            "Accept": "application/json",
            "X-Plex-Token": query.get("token", ""),
            "X-Plex-Client-Identifier": client_id,
            "X-Plex-Product": "Caldera Bridge",
            "X-Plex-Device-Name": quote(name, safe=" "),  # headers are Latin-1
        }
        self._opener = urllib.request.build_opener(_NoRedirects)

    def _open(self, path: str, method: str = "GET", start: int = 0) -> Any:
        if not path.startswith("/"):
            raise ValueError("not a path on the Plex server")
        request = urllib.request.Request(
            self._base + path, headers=self._headers, method=method
        )
        if start:
            request.add_header("Range", f"bytes={start}-")
        return self._opener.open(request, timeout=20)

    async def get(self, path: str, method: str = "GET") -> dict[str, Any]:
        def run() -> dict[str, Any]:
            with self._open(path, method) as response:
                return json.load(response)["MediaContainer"]

        return await asyncio.to_thread(run)

    async def create_queue(self, query: dict[str, str]) -> dict[str, Any]:
        """Create the play queue that a createPlayQueue request describes."""
        params = {"type": "audio", "repeat": "0", "own": "1"}
        for name in ("type", "uri", "key", "shuffle", "repeat", "includeExternalMedia"):
            if name in query:
                params[name] = query[name]
        return await self.get("/playQueues?" + urlencode(params), "POST")

    async def whole_queue(self, queue: dict[str, Any]) -> dict[str, Any]:
        """Return all of a queue; Plex answers with a window of a long one."""
        total = int(queue.get("playQueueTotalCount") or 0)
        if len(queue.get("Metadata") or []) >= total:
            return queue
        return await self.read_queue(queue["playQueueID"], total)

    async def read_queue(self, queue_id: Any, window: int) -> dict[str, Any]:
        params = urlencode({"own": "1", "window": window})
        return await self.get(f"/playQueues/{queue_id}?{params}")

    async def shuffle(self, queue_id: Any, on: bool) -> None:
        """Let the server reorder the queue, so every Plex app sees the same."""
        action = "shuffle" if on else "unshuffle"

        def run() -> None:
            with self._open(f"/playQueues/{queue_id}/{action}", "PUT") as response:
                response.read()

        await asyncio.to_thread(run)

    async def report(self, now: dict[str, Any], state: str, ms: int) -> None:
        """Tell the server what is heard: it only sees files being downloaded."""
        params = {
            "ratingKey": now["ratingKey"],
            "key": now.get("key", ""),
            "state": state,
            "time": ms,
            "duration": now["duration"],
            "playQueueItemID": now["playQueueItemID"],
            "hasMDE": 1,
        }

        def run() -> None:
            with self._open("/:/timeline?" + urlencode(params)) as response:
                response.read()

        await asyncio.to_thread(run)

    async def download(self, key: str, folder: str) -> str:
        """Fetch a file whole: ffmpeg cannot read every format from a pipe.

        Python does not report a connection that closes early, so compare the size
        and fetch what is missing.
        """
        handle, path = tempfile.mkstemp(dir=folder)
        os.close(handle)

        def run() -> tuple[int, int]:
            have = os.path.getsize(path)
            with self._open(key, start=have) as response:
                if response.status != 206:
                    have = 0  # the whole file again
                total = have + int(response.headers.get("Content-Length") or 0)
                with open(path, "r+b") as out:
                    out.truncate(have)
                    out.seek(have)
                    shutil.copyfileobj(response, out)
                    return out.tell(), total

        for _ in range(DOWNLOAD_ATTEMPTS):
            size, total = await asyncio.to_thread(run)
            if size >= total:
                return path
            self.log("download_short", key=key, size=size, total=total)
        raise OSError(f"got {size} of {total} bytes")

    def track(self, item: dict[str, Any], folder: str) -> Track:
        async def fetch() -> str:
            full = item
            if not full.get("Media"):  # some queue items come without their files
                full = (await self.get(item["key"]))["Metadata"][0]
            return await self.download(full["Media"][0]["Part"][0]["key"], folder)

        return Track(
            item.get("title", ""), int(item.get("duration") or 0), fetch, meta=item
        )


def selected_index(queue: dict[str, Any], key: str | None = None) -> int:
    """Return where a queue starts: the server's selection, else the given key."""
    items = queue.get("Metadata") or []
    selected = queue.get("playQueueSelectedItemID")
    for i, item in enumerate(items):
        if selected is not None and item.get("playQueueItemID") == selected:
            return i
    for i, item in enumerate(items):
        if key and item.get("key") == key:
            return i
    return 0


class PlayerRoom(Room):
    """A room that plays what Plexamp casts to it."""

    def __init__(self, host: MeshHost, config: RoomConfig, folder: str) -> None:
        super().__init__(host, config)
        self.folder = folder
        self.player: Player = None  # type: ignore[assignment]  # set by amain
        self.plex: PlexServer | None = None
        self.queue: dict[str, Any] = {}
        self._cast = 0
        self._queue_lock = asyncio.Lock()
        self.reporting = False
        self._report_lock = asyncio.Lock()
        # What the server was last told, and what was last seen playing.
        self._reported: tuple[PlexServer, str, str, float] | None = None
        self._seen: dict[str, Any] = {}
        self._report_refused: PlexServer | None = None
        self._logged_state = ""

    async def start(self) -> None:
        await super().start()
        if self.reporting:
            self._spawn(self._report_loop())

    # ------------------------------------------------------------------ Plex server
    async def _report_loop(self) -> None:
        while True:
            await self.report()
            await asyncio.sleep(0.5)

    async def report(self) -> None:
        """Report changes at once and progress every REPORT_INTERVAL seconds."""
        async with self._report_lock:
            now, plex = self.playback(), self.plex
            if self._reported is not None:
                server, item, state, at = self._reported
                seen = self._seen
                looped = (  # repeating one track starts a new play of it
                    now is not None
                    and seen["time"] > seen["duration"] - LOOP_MARGIN
                    and now["time"] < LOOP_MARGIN
                )
                if (
                    now is None
                    or plex is not server
                    or now["playQueueItemID"] != item
                    or looped
                ):
                    self._reported = None
                    await self._send_report(server, seen, "stopped")
                elif now["state"] == state and time.monotonic() - at < REPORT_INTERVAL:
                    self._seen = now
                    return
            if now is None or plex is None:
                return
            self._seen = now
            self._reported = (
                plex,
                now["playQueueItemID"],
                now["state"],
                time.monotonic(),
            )
            await self._send_report(plex, now, now["state"])

    async def _send_report(
        self, plex: PlexServer, now: dict[str, Any], state: str
    ) -> None:
        if plex is self._report_refused:
            return
        try:
            await plex.report(now, state, now["time"])
        except (
            OSError,
            HTTPException,
        ) as err:  # never worth interrupting the music for
            self.log("report_failed", error=repr(err))
            if getattr(err, "code", None) == 401:
                self._report_refused = plex  # until something new is cast
        else:
            self.log("reported", state=state, title=now.get("title"), ms=now["time"])

    # ------------------------------------------------------------------ reporting
    def playback(self) -> dict[str, Any] | None:
        """Return the playback state in the names the mesh events use."""
        player = self.player
        track = player.track
        if player.mode == "stopped" or track is None or self.plex is None:
            return None
        index, ms = player.position()
        meta = track.meta
        names = (
            *("key", "title", "thumb", "parentKey", "parentTitle", "parentThumb"),
            *("grandparentKey", "grandparentTitle", "grandparentThumb"),
        )
        return {
            **{name: meta[name] for name in names if meta.get(name)},
            "duration": track.duration_ms,
            "hasNextTrack": index + 1 < len(player.tracks)
            or player.repeat == REPEAT_ALL,
            "playQueueID": str(self.queue.get("playQueueID", "")),
            "playQueueItemID": str(meta.get("playQueueItemID", "")),
            "playQueueSource": self.plex.machine_id,
            "ratingKey": str(meta.get("ratingKey", "")),
            "source": self.plex.machine_id,
            "state": player.state,
            "time": min(ms, track.duration_ms) if track.duration_ms else ms,
        }

    def upstream_player(self) -> dict[str, Any] | None:
        """Put our own playback where a pass-through room reports its node's."""
        now = self.playback()
        if now is not None:
            del now["ratingKey"]  # a real node does not send it here
        return now

    def timeline_xml(self, query: dict[str, str]) -> str | None:
        """Return the timeline while playing.

        The attributes follow Caldera Sonos Bridge (GPL-3.0, meltface-80), which
        Plexamp accepts; a real node's answer while playing has not been captured
        yet (see --capture-timeline).
        """
        now = self.playback()
        if now is None or self.plex is None:
            return None
        meta = self.player.track.meta
        attributes = {
            "type": "music",
            "state": now["state"],
            "time": now["time"],
            "duration": now["duration"],
            "seekRange": f"0-{now['duration']}",
            "controllable": CONTROLLABLE,
            "volume": self.volume,
            "mute": 0,
            "shuffle": int(bool(self.queue.get("playQueueShuffled"))),
            "repeat": self.player.repeat,
            "key": now.get("key", ""),
            "ratingKey": meta.get("ratingKey", ""),
            "containerKey": f"/playQueues/{now['playQueueID']}",
            "playQueueID": now["playQueueID"],
            "playQueueItemID": now["playQueueItemID"],
            "playQueueVersion": self.queue.get("playQueueVersion", 1),
            "playQueueItemCount": len(self.player.tracks),
            "machineIdentifier": self.plex.machine_id,
            "protocol": self.plex.protocol,
            "address": self.plex.address,
            "port": self.plex.port,
            "providerIdentifier": "com.plexapp.plugins.library",
        }
        container = {
            "commandID": query.get("commandID", "0"),
            "location": "fullScreenMusic",
            "machineIdentifier": self.machine_id,
        }
        return (
            f"<MediaContainer {_attributes(container)}>\n"
            f"  <Timeline {_attributes(attributes)}/>\n"
            '  <Timeline type="video" state="stopped"/>\n'
            '  <Timeline type="photo" state="stopped"/>\n</MediaContainer>\n'
        )

    # ------------------------------------------------------------------ requests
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
        if method != "OPTIONS" and path == "/player/timeline/poll":
            if query.get("wait") == "1":
                await self.host.wait_change(5.0)
            xml = self.timeline_xml(query)
            if self._logged_state != self.player.state:
                self._logged_state = self.player.state
                self.log("timeline", state=self.player.state, xml=xml)
            if xml is not None:
                await self._write(writer, "200 OK", xml.encode(), "text/xml")
                return True
            query = {**query, "wait": "0"}  # already waited
        elif method != "OPTIONS" and path.startswith("/player/playback/"):
            command = path.rsplit("/", 1)[-1]
            if command not in ("setSinksForSource", "setSinkVolume"):
                self.command(command, query)
                await self._write(writer, "200 OK")
                return True
        return await super()._route(writer, ip, method, path, query, headers, target)

    def command(self, name: str, query: dict[str, str]) -> None:
        """Carry out a playback command; unknown ones are logged."""
        player = self.player
        self.log("command", command=name, state=player.state)
        if name in ("createPlayQueue", "playMedia"):
            self._cast += 1
            self._spawn(self._play_queue(name, query, self._cast))
        elif name == "play":
            player.resume()
        elif name == "pause":
            player.pause()
        elif name == "stop":
            self._cast += 1  # also drop a cast that is still loading
            player.stop()
        elif name == "skipNext":
            player.skip()
        elif name == "skipPrevious":
            player.skip(-1)
        elif name == "seekTo" and query.get("offset", "").isdigit():
            player.seek(int(query["offset"]))
        elif name == "skipTo":
            self._skip_to(query)
        elif name == "setParameters":
            self._set_parameters(query)
        elif name == "refreshPlayQueue":
            self._spawn(self._change_queue())
        else:
            self.host.note_unknown("command", command=name, query=query)

    def _set_parameters(self, query: dict[str, str]) -> None:
        if "volume" in query:
            self.set_volume_from(query["volume"], origin="remote")
        if query.get("repeat") in ("0", "1", "2"):
            self.player.set_repeat(int(query["repeat"]))
        if query.get("shuffle") in ("0", "1"):
            self._spawn(self._change_queue(shuffle=query["shuffle"] == "1"))
        if not {"volume", "repeat", "shuffle"} & set(query):
            self.host.note_unknown("parameters", query=query)

    async def _change_queue(self, shuffle: bool | None = None) -> None:
        """Read the queue again, after asking the server to reorder it if need be."""
        async with self._queue_lock:
            plex, cast, queue = self.plex, self._cast, self.queue
            if plex is None or not queue:
                return
            try:
                if shuffle is not None:
                    await plex.shuffle(queue["playQueueID"], shuffle)
                size = max(200, len(self.player.tracks))
                queue = await plex.whole_queue(
                    await plex.read_queue(queue["playQueueID"], size)
                )
                tracks = self._tracks(plex, queue)
            except (OSError, ValueError, KeyError) as err:
                self.log("queue_change_failed", error=repr(err))
                return
            if cast != self._cast or not tracks:
                return
            self.queue = queue
            self.log("queue_changed", items=len(tracks), shuffle=shuffle)
            self.player.update(tracks)
            self.host.changed("queue")

    def _tracks(self, plex: PlexServer, queue: dict[str, Any]) -> list[Track]:
        """Return a queue's tracks, keeping the ones the player already has."""
        have = {}
        if plex is self.plex:
            have = {t.meta.get("playQueueItemID"): t for t in self.player.tracks}
        items = queue.get("Metadata") or []
        if len(items) < int(queue.get("playQueueTotalCount") or 0):
            self.log(
                "queue_partial", items=len(items), total=queue["playQueueTotalCount"]
            )
        return [
            have.get(item.get("playQueueItemID")) or plex.track(item, self.folder)
            for item in items
        ]

    def _skip_to(self, query: dict[str, str]) -> None:
        for index, track in enumerate(self.player.tracks):
            wanted = query.get("playQueueItemID")
            if (wanted and str(track.meta.get("playQueueItemID")) == wanted) or (
                not wanted and track.meta.get("key") == query.get("key")
            ):
                self.player.skip_to(index)
                return
        self.host.note_unknown("skip_target", query=query)

    async def _play_queue(self, name: str, query: dict[str, str], cast: int) -> None:
        try:
            plex = PlexServer(query, self.machine_id, self.name, self.log)
            if name == "createPlayQueue":
                queue = await plex.create_queue(query)
            else:
                container = urlsplit(query.get("containerKey") or query.get("key", ""))
                params = {"own": "1", **dict(parse_qsl(container.query))}
                queue = await plex.get(f"{container.path}?{urlencode(params)}")
            queue = await plex.whole_queue(queue)
            items = queue.get("Metadata") or []
            if not items:
                raise ValueError("the play queue is empty")
        except (OSError, ValueError, KeyError) as err:
            self.log("cast_failed", error=repr(err))
            return
        try:
            if self.membership:  # cast to it alone, so take it out of its group
                await self.leave()
            await self.player.speaker.stand_alone()
        except (OSError, ValueError) as err:
            self.log("speaker_ungroup_failed", error=repr(err))
        if cast != self._cast:
            return  # something newer was cast, or playback was stopped
        index = selected_index(queue, query.get("key"))
        # Not playQueueSelectedItemOffset: that is the track's place in the queue.
        offset = query.get("offset") or 0
        self.log(
            "queue",
            id=queue.get("playQueueID"),
            items=len(items),
            total=queue.get("playQueueTotalCount"),  # larger: Plex sent a window
            index=index,
            fields=sorted(items[index]),
        )
        tracks = self._tracks(plex, queue)
        self.plex, self.queue = plex, queue
        repeat = query.get("repeat", "0")
        self.player.repeat = int(repeat) if repeat in ("1", "2") else 0
        # Plexamp sends paused=1 when it moves paused music to this player.
        self.player.load(tracks, index, int(offset), paused=query.get("paused") == "1")
        self._spawn(self._fill_queue(cast))

    async def _fill_queue(self, cast: int) -> None:
        for delay in FILL_DELAYS:
            total = int(self.queue.get("playQueueTotalCount") or 0)
            if len(self.player.tracks) >= total:
                return
            await asyncio.sleep(delay)
            if cast != self._cast:
                return
            await self._change_queue()


def _attributes(values: dict[str, Any]) -> str:
    return " ".join(f"{name}={quoteattr(str(v))}" for name, v in values.items())


class SpeakerGroups:
    """Carry group and volume changes from the mesh to the speakers."""

    def __init__(self) -> None:
        self.host: MeshHost = None  # type: ignore[assignment]  # set by amain
        self._volumes: dict[str, asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()
        self._lock = asyncio.Lock()

    def on_membership(self, room: PlayerRoom, source: str | None) -> None:
        print(f"** {room.name}: membership -> {source}", flush=True)
        leader = self.host.rooms.get(source or "")
        entity = getattr(room.player.speaker, "entity", room.name)

        async def run() -> None:
            async with self._lock:
                try:
                    if leader is None:
                        await room.player.speaker.unjoin()
                    else:
                        room.player.stop()  # it plays the leader's audio from now on
                        await leader.player.speaker.join([entity])
                    room.log("speaker_grouped", leader=leader and leader.name)
                except (OSError, ValueError) as err:
                    room.log("speaker_group_failed", error=repr(err))

        task = asyncio.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def on_volume(self, room: PlayerRoom, volume: int) -> None:
        task = self._volumes.get(room.uuid)
        if task is None or task.done():
            self._volumes[room.uuid] = asyncio.create_task(self._set_volume(room))

    async def _set_volume(self, room: PlayerRoom) -> None:
        """Follow a dragged slider, sending only the newest value each time."""
        sent = None
        while sent != room.volume:
            sent = room.volume
            try:
                await room.player.speaker.set_volume(sent)
            except (OSError, ValueError) as err:
                room.log("speaker_volume_failed", error=repr(err))
                return


async def adopt_groups(host: MeshHost) -> None:
    """Show Plexamp the groups the speakers are already in."""
    rooms = {getattr(r.player.speaker, "entity", ""): r for r in host.rooms.values()}
    for room in host.rooms.values():
        state = await room.player.speaker.state()
        if state.get("follower") and (leader := rooms.get(state["group"][0])):
            await room.join(leader.uuid)


async def capture_timeline(address: str, log_dir: str) -> None:
    """Save a real node's timeline, with tokens redacted."""
    ip, _, port = address.partition(":")
    target = "/player/timeline/poll?wait=0&includeMetadata=1&commandID=1&type=music"
    headers = {"X-Plex-Client-Identifier": "caldera-bridge-probe"}
    response = await http_get(ip, int(port or 32500), target, headers)
    text = redact_str(response.body.decode("utf-8", "replace"))
    os.makedirs(log_dir, exist_ok=True)
    path = os.path.join(log_dir, "timeline.xml")
    with open(path, "w", encoding="utf-8") as out:
        out.write(text)
    print(text)
    print(f"{response.status}; saved to {path}")


def status(host: MeshHost) -> None:
    for room in host.rooms.values():
        index, ms = room.player.position()
        track = room.player.track
        print(
            f"  {room.name}: {room.player.state}, volume {room.volume}, "
            f"group {room.membership or '-'}, track {index + 1} "
            f"{track.title if track else '-'} at {ms / 1000:.1f} s",
            flush=True,
        )


async def add_rooms(
    args: argparse.Namespace, host: MeshHost, server: Any, folder: str
) -> None:
    """Create one playing room for each --room."""
    ha = None if args.dry_run else HomeAssistant.from_env(args.ha)
    for i, spec in enumerate(args.room):
        name, _, entity = spec.partition("=")
        identity, _ = load_identity(args.state_dir, name, None)
        config = RoomConfig(
            name=name,
            uuid=identity["uuid"],
            machine_id=identity["machine_id"],
            mesh_port=args.port + i,
            companion_port=args.companion_port + i,
        )
        room = PlayerRoom(host, config, folder)
        room.reporting = args.report
        room.player = Player(
            server,
            HomeAssistantSpeaker(ha, entity) if ha else SilentSpeaker(),
            room.log,
            on_change=lambda: host.changed("playback"),
            latency=args.latency,
            restart_after=args.restart_after,
        )
        if (volume := (await room.player.speaker.state()).get("volume")) is not None:
            room.volume = round(volume * 100)
        host.rooms[room.uuid] = room
        print(f"{name}: uuid={room.uuid}", flush=True)


async def amain(args: argparse.Namespace) -> None:
    if args.capture_timeline:
        await capture_timeline(args.capture_timeline, args.log_dir)
        return
    log = JsonlLog(args.log_dir, "player-probe")
    groups = SpeakerGroups()
    host = groups.host = MeshHost(
        HostConfig(
            ip=args.ip,
            allowed=[ipaddress.ip_network(a, strict=False) for a in args.allow],
            enable_beacon=not args.no_discovery,
            enable_gdm=not args.no_discovery,
            allow_sources=True,  # these rooms have audio, so they may lead
        ),
        listener=groups,
        log_hook=log,
    )
    server = make_server(args, host.log)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        try:
            await add_rooms(args, host, server, folder)
            await adopt_groups(host)
            await server.start()
            await host.start()
            print(f"log: {log.path}\nType status or quit.", flush=True)
            lines = await stdin_lines()
            while await lines.get() not in (None, "quit", "exit"):
                status(host)
        finally:
            for room in host.rooms.values():
                await room.player.close()
                if room.reporting:
                    await room.report()  # the server should not think it plays on
            await host.stop()
            await server.stop()
            log.close()


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_stream_arguments(ap)
    ap.add_argument(
        "--room",
        action="append",
        default=[],
        help='"NAME=media_player.entity", or just "NAME" with --dry-run (repeatable)',
    )
    ap.add_argument(
        "--allow",
        action="append",
        default=[],
        help="IP or CIDR of the phone; leave the real node out (repeatable)",
    )
    ap.add_argument(
        "--report",
        action="store_true",
        help="tell the Plex server what is played (now playing, history)",
    )
    ap.add_argument("--port", type=int, default=1998, help="first mesh port")
    ap.add_argument("--companion-port", type=int, default=32500, help="first one")
    ap.add_argument("--no-discovery", action="store_true", help="no beacon or GDM")
    ap.add_argument("--state-dir", default="state")
    ap.add_argument(
        "--capture-timeline",
        metavar="IP[:PORT]",
        help="save a real node's timeline and exit",
    )
    args = ap.parse_args()
    if not args.capture_timeline:
        check_stream_arguments(ap, args)
        if not args.room:
            ap.error("give at least one --room")
        if not args.dry_run and not all("=" in room for room in args.room):
            ap.error('give each room as "NAME=media_player.entity"')
    try:
        asyncio.run(amain(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
