"""A room that plays what Plexamp casts to it, without a Caldera node."""

from __future__ import annotations

import asyncio
from http.client import HTTPException
from itertools import pairwise, takewhile
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit
from xml.sax.saxutils import quoteattr

from ..const import CONTROLLABLE
from ..room import Room, RoomConfig
from .levelling import same_album
from .player import REPEAT_ALL, Player
from .plex import PlexServer, selected_index
from .stream import Track

if TYPE_CHECKING:
    from ..host import MeshHost

# Plex may first send only part of a long queue; ask again after these seconds.
FILL_DELAYS = (3.0, 10.0, 30.0)
REPORT_INTERVAL = 10.0
SHUFFLE_ANSWER = 5.0  # seconds after which a shuffle command is answered anyway
LOOP_MARGIN = 3000  # ms from a track's ends, to tell a repeat from a seek


class PlayerRoom(Room):
    """A room that plays what Plexamp casts to it."""

    def __init__(self, host: MeshHost, config: RoomConfig, folder: str) -> None:
        super().__init__(host, config)
        self.folder = folder
        self.player: Player = None  # type: ignore[assignment]  # set by the owner
        self.plex: PlexServer | None = None
        self.queue: dict[str, Any] = {}
        self._cast = 0
        self._queue_lock = asyncio.Lock()
        self._shuffling: asyncio.Task | None = None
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
                if query.get("shuffle") and self._shuffling is not None:
                    # Plexamp seems to read the queue once it has the answer. Before
                    # the server has shuffled, that would be the old order.
                    await asyncio.wait({self._shuffling}, timeout=SHUFFLE_ANSWER)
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
        elif name == "playPause":
            (player.pause if player.mode == "playing" else player.resume)()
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
            change = self._change_queue(shuffle=query["shuffle"] == "1")
            self._shuffling = self._spawn(change)
        if not {"volume", "repeat", "shuffle"} & set(query):
            self.host.note_unknown("parameters", query=query)

    async def _change_queue(self, shuffle: bool | None = None) -> None:
        """Read the queue again, after asking the server to reorder it if need be."""
        async with self._queue_lock:
            plex, cast, queue = self.plex, self._cast, self.queue
            if plex is None or not queue:
                return
            try:
                if shuffle:
                    await self._put_first(plex, queue["playQueueID"])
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
            self._log_change(tracks, shuffle)
            self.player.update(tracks)
            self.host.changed("queue")

    async def _put_first(self, plex: PlexServer, queue_id: Any) -> None:
        """Move the current track to the start, so that all the others follow it.

        The server keeps the first track where it is when it shuffles. On the last
        one, Plexamp would mostly be left with nothing up next.
        """
        track = self.player.track
        if track is None or track is self.player.tracks[0]:
            return
        try:
            await plex.move_first(queue_id, track.meta["playQueueItemID"])
        except (OSError, HTTPException, KeyError) as err:  # shuffle all the same
            self.log("move_failed", error=repr(err))

    def _log_change(self, tracks: list[Track], shuffle: bool | None) -> None:
        """Log how the server changed the queue, and where that leaves our place."""
        old, current = self.player.tracks, self.player.track
        selected = self.queue.get("playQueueSelectedItemID")
        ids = [track.meta.get("playQueueItemID") for track in tracks]
        known = set(map(id, old))
        pairs = zip(old, tracks, strict=False)
        self.log(
            "queue_changed",
            items=len(tracks),
            total=self.queue.get("playQueueTotalCount"),
            version=self.queue.get("playQueueVersion"),
            shuffle=shuffle,
            # Places in the new queue, None if not in it: ours, and the server's.
            index=tracks.index(current) if current in tracks else None,
            selected=ids.index(selected) if selected in ids else None,
            known=sum(id(track) in known for track in tracks),
            same_start=sum(
                1 for _ in takewhile(lambda pair: pair[0] is pair[1], pairs)
            ),
            before=len(old),
        )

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
        level = self.player.server.level
        tracks = [
            have.get(item.get("playQueueItemID"))
            or plex.track(item, self.folder, level)
            for item in items
        ]
        # Next to another song from its album, a track keeps its place in the album's
        # loudness. The one playing is left alone: its volume must not jump.
        beside = set()
        for one, other in pairwise(tracks):
            if same_album(one.meta, other.meta):
                beside |= {id(one), id(other)}
        for track in tracks:
            if track is not self.player.track:
                track.as_album = id(track) in beside
        return tracks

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
            # Cast to it alone, so take it out of the group it is in.
            await self.player.speaker.stand_alone()
            if self.membership:
                await self.leave()
        except Exception as err:  # whatever the speaker raises; try to play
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
