"""Play Plex queues on Home Assistant's speakers, without a Caldera node.

Every room can be cast to and can lead a group. The bridge fetches the tracks from
the Plex server, joins them into one stream with Home Assistant's ffmpeg, and has the
speaker play that stream; its group plays along.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import time
from typing import TYPE_CHECKING, Any

from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.components.media_player.const import (
    ATTR_GROUP_MEMBERS,
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MEDIA_CONTENT_TYPE,
    ATTR_MEDIA_EXTRA,
    DOMAIN as MEDIA_PLAYER_DOMAIN,
    SERVICE_JOIN,
    SERVICE_PLAY_MEDIA,
    SERVICE_UNJOIN,
    MediaType,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_MEDIA_PAUSE,
    SERVICE_MEDIA_PLAY,
    SERVICE_MEDIA_STOP,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .bridge import _LOGGER, Bridge
from .const import (
    CONF_QUALITY,
    CONF_STREAM_PORT,
    DEFAULT_STREAM_PORT,
    MEMBERSHIP_SETTLE_SECONDS,
    QUALITY_HIGH,
    QUALITY_ORIGINAL,
    STREAM_LATENCY_SECONDS,
)
from .snapjack import RoomConfig
from .snapjack.playback import STATION, Format, Player, PlayerRoom, StreamServer

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry


class MediaPlayerSpeaker:
    """A media player entity, as the library's player sees a speaker."""

    def __init__(self, bridge: DirectBridge, eid: str) -> None:
        """Remember the entity."""
        self.bridge, self.eid = bridge, eid

    async def _call(self, service: str, **data: Any) -> None:
        await self.bridge.async_media_player(service, self.eid, **data)

    async def play(self, url: str) -> None:
        """Play a stream."""
        await self._call(
            SERVICE_PLAY_MEDIA,
            **{
                ATTR_MEDIA_CONTENT_ID: url,
                ATTR_MEDIA_CONTENT_TYPE: MediaType.MUSIC,
                # For players that do not read the details in the stream. It names
                # the stream, as they would show a song's title for all of it.
                ATTR_MEDIA_EXTRA: {"title": STATION},
            },
        )

    async def pause(self) -> None:
        """Pause it."""
        await self._call(SERVICE_MEDIA_PAUSE)

    async def resume(self) -> None:
        """Go on where it was paused."""
        await self._call(SERVICE_MEDIA_PLAY)

    async def stop(self) -> None:
        """Stop playing."""
        await self._call(SERVICE_MEDIA_STOP)

    async def stand_alone(self) -> None:
        """Leave a group led by another speaker: it would play what that plays."""
        if self.bridge.leader_of(self.eid) is None:
            return
        self.bridge.settle_membership(self.eid)
        await self._call(SERVICE_UNJOIN)
        for _ in range(20):  # the state follows a moment later
            if self.bridge.leader_of(self.eid) is None:
                return
            await asyncio.sleep(0.25)

    async def state(self) -> dict[str, Any]:
        """Return the state, and whether another speaker leads its group."""
        state = self.bridge.hass.states.get(self.eid)
        return {
            "state": state.state if state else None,
            "follower": self.bridge.leader_of(self.eid) is not None,
        }


class DirectBridge(Bridge):
    """Runs rooms that play, and lead groups, on their own."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Read the configuration; nothing is opened until async_start."""
        super().__init__(hass, entry)
        self.server: StreamServer | None = None
        self._folder: str | None = None
        self._group_lock = asyncio.Lock()

    # ------------------------------------------------------------------ lifecycle
    def _players(self) -> list[str]:
        return list(self.room_entities)

    async def _async_prepare(self, ip: str) -> None:
        self.host.cfg.allow_sources = True  # these rooms have audio to share
        self._folder = await self.hass.async_add_executor_job(
            tempfile.mkdtemp, None, "caldera_bridge_"
        )
        quality = self.entry.options.get(CONF_QUALITY)
        self.server = StreamServer(
            ip,
            int(self.entry.options.get(CONF_STREAM_PORT, DEFAULT_STREAM_PORT)),
            self.host.log,
            ffmpeg=get_ffmpeg_manager(self.hass).binary,
            fmt=Format(96000, 24) if quality == QUALITY_HIGH else Format(),
            original=quality == QUALITY_ORIGINAL,
        )
        await self.server.start()

    def _add_room(self, eid: str, config: RoomConfig) -> PlayerRoom:
        room = PlayerRoom(self.host, config, self._folder)
        room.reporting = True
        room.player = Player(
            self.server,
            MediaPlayerSpeaker(self, eid),
            room.log,
            on_change=lambda: self.host.changed("playback"),
            latency=STREAM_LATENCY_SECONDS,
        )
        return self.host.add(room)

    async def async_stop(self) -> None:
        """Stop playing, then close every port and delete the fetched tracks."""
        for room in self.rooms.values():
            await room.player.close()
            await room.report()  # Plex should not think it plays on
        await super().async_stop()
        if self.server is not None:
            await self.server.stop()
        if self._folder is not None:
            await self.hass.async_add_executor_job(shutil.rmtree, self._folder, True)

    async def async_media_player(self, service: str, eid: str, **data: Any) -> None:
        """Call a media player service and wait for it."""
        await self.hass.services.async_call(
            MEDIA_PLAYER_DOMAIN, service, {ATTR_ENTITY_ID: eid, **data}, blocking=True
        )

    # ------------------------------------------------------------------ groups
    def _members(self, eid: str) -> list[str]:
        state = self.hass.states.get(eid)
        return list(state.attributes.get(ATTR_GROUP_MEMBERS) or []) if state else []

    def leader_of(self, eid: str) -> str | None:
        """Return the speaker that leads this one's group, None if it is itself.

        Home Assistant lists the leader of a group first.
        """
        members = self._members(eid)
        return members[0] if members and members[0] != eid else None

    def settle_membership(self, eid: str) -> None:
        """Ignore the group Home Assistant reports until a change has landed."""
        self._membership_settle[eid] = time.monotonic() + MEMBERSHIP_SETTLE_SECONDS
        self._resync_later(eid, "membership", MEMBERSHIP_SETTLE_SECONDS)

    async def _async_apply_membership(self, eid: str, source: str | None) -> None:
        room, leader = self.rooms[eid], self.entity_of.get(source or "")
        if source is not None and leader is None:
            _LOGGER.debug("%s was grouped with %s, which is no room", eid, source)
            await room.leave()
            return
        try:
            async with self._group_lock:
                if leader is not None:
                    # Finish stopping first: afterwards it would stop the group.
                    room.player.stop()
                    await room.player.settle()
                    members = {*self._members(leader), eid} - {leader}
                    await self.async_media_player(
                        SERVICE_JOIN, leader, **{ATTR_GROUP_MEMBERS: sorted(members)}
                    )
                elif self.leader_of(eid) is not None:
                    await self.async_media_player(SERVICE_UNJOIN, eid)
        except HomeAssistantError as err:
            _LOGGER.warning(
                "Could not %s %s: %s", "group" if leader else "ungroup", eid, err
            )
            self._membership_settle.pop(eid, None)
            await self._async_sync_membership(eid)
            return
        self.settle_membership(eid)

    # ------------------------------------------------------------------ HA → mesh
    @callback
    def _async_state_changed(self, event: Event[EventStateChangedData]) -> None:
        self._spawn(self._async_sync_room(event.data["entity_id"]), "sync room")

    async def _async_sync_room(self, eid: str) -> None:
        await super()._async_sync_room(eid)
        room = self.rooms[eid]
        if not room.available and room.player.mode != "stopped":
            room.player.stop()  # nobody hears it, and it must not be reported

    async def _async_sync_membership(self, eid: str) -> None:
        room = self.rooms[eid]
        if not room.available or time.monotonic() < self._membership_settle.get(eid, 0):
            return
        leader = self.rooms.get(self.leader_of(eid) or "")
        source = leader.uuid if leader is not None else None
        if room.membership == source:
            return
        if room.membership is not None:
            await room.leave()
        if source is not None:
            room.player.stop_quietly()
            await room.join(source)

    # ------------------------------------------------------------------ diagnostics
    def diagnostics(self) -> dict[str, Any]:
        """Return the bridge's view, for the diagnostics download."""
        return {
            "rooms": {
                eid: {
                    "uuid": room.uuid,
                    "leader": self.leader_of(eid),
                    "player": room.player.state,
                    "tracks": len(room.player.tracks),
                }
                for eid, room in self.rooms.items()
            },
            "host": self.host.diagnostics() if self.host else None,
        }
