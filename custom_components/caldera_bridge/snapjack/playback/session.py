"""Everything that rooms need to play, set up and cleaned up in one place."""

from __future__ import annotations

import asyncio
import shutil
import tempfile

from ..host import MeshHost
from ..room import RoomConfig
from .player import Player, Speaker
from .room import PlayerRoom
from .stream import StreamServer


class Playback:
    """Rooms of a host that play on speakers, and what they share.

    Call start(), add_room() for each speaker, then the host's start(). To end, call
    stop_playing(), the host's stop(), then stop(), also when starting failed.
    """

    def __init__(
        self,
        host: MeshHost,
        server: StreamServer,
        *,
        latency: float = 0.0,
        reporting: bool = True,
        restart_after: float | None = None,
    ) -> None:
        self.host, self.server = host, server
        self.latency = latency  # seconds from first byte sent to sound
        self.reporting = reporting  # tell the Plex server what is played
        self.restart_after = restart_after  # new stream after a pause this long
        self.rooms: list[PlayerRoom] = []
        self.folder: str | None = None  # the fetched tracks

    async def start(self) -> None:
        """Start serving streams; raises OSError if the port is taken."""
        self.host.cfg.allow_sources = True  # these rooms have audio to share
        self.folder = await asyncio.to_thread(tempfile.mkdtemp, None, "snapjack_")
        await self.server.start()

    def add_room(self, config: RoomConfig, speaker: Speaker) -> PlayerRoom:
        """Add a room that plays on a speaker; call before the host's start()."""
        if self.folder is None:
            raise RuntimeError("start playback before adding rooms")
        room = PlayerRoom(self.host, config, self.folder)
        room.reporting = self.reporting
        room.player = Player(
            self.server,
            speaker,
            room.log,
            on_change=lambda: self.host.changed("playback"),
            latency=self.latency,
            restart_after=self.restart_after,
        )
        self.host.add(room)
        self.rooms.append(room)
        return room

    async def stop_playing(self) -> None:
        """Stop every speaker, while the rooms can still report it."""
        for room in self.rooms:
            await room.player.close()
            if room.reporting:
                await room.report()  # Plex should not think it plays on

    async def stop(self) -> None:
        """Stop serving streams and delete the fetched tracks."""
        await self.server.stop()
        if self.folder is not None:
            await asyncio.to_thread(shutil.rmtree, self.folder, True)
