#!/usr/bin/env python3
"""Steps 2 and 3 of issue #1: rooms that play a Plex queue without a Caldera node.

Step 2, grouping with the real node switched off; nothing is played, the audio is
discarded, but Plexamp sees a playing room:
  py -3 dev/player_probe.py --ip 192.168.10.76 --allow 192.168.10.148 --dry-run \
      --room "Probe One" --room "Probe Two"

Step 3, real speakers through Home Assistant:
  set HA_TOKEN=<long-lived token>
  py -3 dev/player_probe.py --ip 192.168.10.76 --allow 192.168.10.148 \
      --ha http://192.168.10.171:8123 \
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
import ipaddress
import os
import tempfile
from typing import Any

from fake_node import load_identity
from snapjack import HostConfig, MeshHost, RoomConfig
from snapjack.log import JsonlLog, redact_str
from snapjack.playback import Player, PlayerRoom
from snapjack.proxy import http_get
from speakers import HomeAssistant, HomeAssistantSpeaker, SilentSpeaker
from stream_test import (
    add_stream_arguments,
    check_stream_arguments,
    make_server,
    stdin_lines,
)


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
                        # Finish stopping first: afterwards it would stop the group.
                        room.player.stop()
                        await room.player.settle()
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
        host.add(room)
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
