"""Connect virtual rooms in the Caldera mesh to Home Assistant media players.

This is the bridge that plays through a Caldera node; see direct.py for the one that
plays on the speakers itself.

Every player is a room in Plexamp. The anchor's room passes playback through to
the real Caldera node (which plays into the anchor) and leads the groups, so each
slider in Plexamp is the volume of a real speaker.

Plexamp → Home Assistant
    ticking a room in the Caldera node's group   media_player.join on the anchor
    unticking it                                 media_player.unjoin on its player
    a room's volume slider                       media_player.volume_set (latest wins)
Home Assistant → Plexamp
    a player joins or leaves the anchor's group  the room joins or leaves in the mesh
    a player's volume changes                    the room's volume
    a player becomes unavailable                 the room disappears from the mesh
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import secrets
import time
from typing import TYPE_CHECKING, Any
import uuid as uuidlib

from homeassistant.components import network
from homeassistant.components.media_player.const import (
    ATTR_GROUP_MEMBERS,
    ATTR_MEDIA_VOLUME_LEVEL,
    DOMAIN as MEDIA_PLAYER_DOMAIN,
    SERVICE_JOIN,
    SERVICE_UNJOIN,
)
from homeassistant.const import ATTR_ENTITY_ID, SERVICE_VOLUME_SET, STATE_UNAVAILABLE
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from .const import (
    COMPANION_PORT_BASE,
    CONF_ANCHOR,
    CONF_IDENTITIES,
    CONF_NODE_UUID,
    CONF_ROOMS,
    MEMBERSHIP_SETTLE_SECONDS,
    MESH_PORT_BASE,
    VOLUME_SETTLE_SECONDS,
)
from .snapjack import HostConfig, MeshHost, Room, RoomConfig, Upstream

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)


async def async_local_address(
    hass: HomeAssistant,
) -> tuple[str, list[ipaddress.IPv4Network]]:
    """Return the address to advertise and the networks allowed to talk to us."""
    ip = await network.async_get_source_ip(hass)
    networks = []
    for adapter in await network.async_get_adapters(hass):
        for addr in adapter["ipv4"]:
            if addr["address"] == ip:
                networks.append(
                    ipaddress.ip_network(f"{ip}/{addr['network_prefix']}", strict=False)
                )
    return ip, networks or [ipaddress.ip_network(f"{ip}/24", strict=False)]


def new_identities(
    identities: dict[str, dict[str, Any]], entity_ids: list[str]
) -> dict[str, dict[str, Any]]:
    """Return identities with a stable uuid, Plex id and free ports for new players."""
    out = {eid: dict(ident) for eid, ident in identities.items()}
    used_mesh = {i["mesh_port"] for i in out.values()}
    used_companion = {i["companion_port"] for i in out.values()}
    for eid in entity_ids:
        if eid in out:
            continue
        n = 0
        while (
            MESH_PORT_BASE + n in used_mesh or COMPANION_PORT_BASE + n in used_companion
        ):
            n += 1
        out[eid] = {
            "uuid": str(uuidlib.uuid4()),
            "machine_id": "caldera-" + secrets.token_hex(16),
            "mesh_port": MESH_PORT_BASE + n,
            "companion_port": COMPANION_PORT_BASE + n,
        }
        used_mesh.add(MESH_PORT_BASE + n)
        used_companion.add(COMPANION_PORT_BASE + n)
    return out


class Bridge:
    """Runs the rooms of one config entry and keeps them in step with their players."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Read the configuration; nothing is opened until async_start."""
        self.hass = hass
        self.entry = entry
        self.node_uuid: str = entry.data.get(CONF_NODE_UUID, "")
        self.anchor: str = entry.options.get(CONF_ANCHOR, "")
        self.room_entities: list[str] = list(entry.options[CONF_ROOMS])
        self.anchor_room: Room | None = None
        self.host: MeshHost | None = None
        self.rooms: dict[str, Room] = {}
        self.entity_of: dict[str, str] = {}
        self._unsub: Any = None
        self._membership_settle: dict[str, float] = {}
        self._volume_settle: dict[str, float] = {}
        self._pending_volume: dict[str, int] = {}
        self._volume_tasks: dict[str, asyncio.Task] = {}
        self._timers: dict[tuple[str, str], Any] = {}

    # ------------------------------------------------------------------ lifecycle
    async def async_start(self) -> None:
        """Open the rooms' ports and start following their players."""
        ip, networks = await async_local_address(self.hass)
        players = self._players()
        identities = new_identities(self.entry.data.get(CONF_IDENTITIES, {}), players)
        if identities != self.entry.data.get(CONF_IDENTITIES):
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, CONF_IDENTITIES: identities}
            )
        self.host = self._create_host(HostConfig(ip=ip, allowed=networks))
        await self._async_prepare(ip)
        for eid in players:
            ident = identities[eid]
            room = self._add_room(
                eid,
                RoomConfig(
                    name=self._name(eid),
                    uuid=ident["uuid"],
                    machine_id=ident["machine_id"],
                    mesh_port=ident["mesh_port"],
                    companion_port=ident["companion_port"],
                ),
            )
            self.rooms[eid] = room
            self.entity_of[room.uuid] = eid
        self.anchor_room = self.rooms.get(self.anchor)
        await self.host.start()
        self._unsub = async_track_state_change_event(
            self.hass, players, self._async_state_changed
        )
        for eid in players:
            await self._async_sync_room(eid)
        _LOGGER.debug(
            "Started %d rooms on %s, playing %s",
            len(self.rooms),
            ip,
            f"through {self.node_uuid}" if self.node_uuid else "directly",
        )

    def _create_host(self, cfg: HostConfig) -> MeshHost:
        """Create the mesh host (a seam for tests)."""
        return MeshHost(cfg, listener=self)

    def _players(self) -> list[str]:
        """Return every player that gets a room."""
        return [*self.room_entities, self.anchor]

    async def _async_prepare(self, ip: str) -> None:
        """Set up what the rooms need, before they are created."""

    def _add_room(self, eid: str, config: RoomConfig) -> Room:
        """Create a player's room; the anchor's plays through the Caldera node."""
        if eid == self.anchor:
            config.upstream = Upstream(uuid=self.node_uuid)
        return self.host.add_room(config)

    async def async_stop(self) -> None:
        """Close every port before the entry unloads."""
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        for cancel in self._timers.values():
            cancel()
        self._timers.clear()
        tasks = list(self._volume_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.host is not None:
            await self.host.stop()

    def _spawn(self, coro: Any, name: str) -> asyncio.Task:
        return self.entry.async_create_task(self.hass, coro, f"caldera_bridge {name}")

    def _resync_later(self, eid: str, what: str, delay: float) -> None:
        """Show what the player settled on once a change has had time to land."""
        key = (what, eid)
        if (cancel := self._timers.pop(key, None)) is not None:
            cancel()

        @callback
        def _resync(_now: Any) -> None:
            self._timers.pop(key, None)
            sync = (
                self._async_sync_membership
                if what == "membership"
                else self._async_sync_volume
            )
            self._spawn(sync(eid), f"resync {what}")

        self._timers[key] = async_call_later(self.hass, delay + 0.1, _resync)

    def _name(self, eid: str) -> str:
        """Return the speaker's name, before its state exists if need be."""
        state = self.hass.states.get(eid)
        if state is not None and state.name and state.name != eid:
            return state.name
        if (entry := er.async_get(self.hass).async_get(eid)) is not None:
            if entry.name:
                return entry.name
            device = (
                dr.async_get(self.hass).async_get(entry.device_id)
                if entry.device_id
                else None
            )
            if device is not None and entry.has_entity_name:
                base = device.name_by_user or device.name or ""
                return f"{base} {entry.original_name or ''}".strip()
            if entry.original_name:
                return entry.original_name
        return eid.split(".", 1)[-1].replace("_", " ").title()

    def _leaders(self) -> set[str]:
        """Return the sources a room can be grouped with: the anchor's, the node."""
        leaders = {self.node_uuid}
        if self.anchor_room is not None:
            leaders.add(self.anchor_room.uuid)
        return leaders

    def _anchor_members(self) -> set[str]:
        state = self.hass.states.get(self.anchor)
        if state is None:
            return set()
        return set(state.attributes.get(ATTR_GROUP_MEMBERS) or []) - {self.anchor}

    # ------------------------------------------------------------------ mesh → HA
    def on_membership(self, room: Room, source: str | None) -> None:
        """Plexamp (or the Caldera node) moved a room in or out of a group."""
        if (eid := self.entity_of.get(room.uuid)) is not None and eid != self.anchor:
            self._membership_settle[eid] = time.monotonic() + MEMBERSHIP_SETTLE_SECONDS
            self._spawn(self._async_apply_membership(eid, source), "membership")

    def on_volume(self, room: Room, volume: int) -> None:
        """Plexamp moved a room's volume slider."""
        if (eid := self.entity_of.get(room.uuid)) is None:
            return
        self._volume_settle[eid] = time.monotonic() + VOLUME_SETTLE_SECONDS
        self._pending_volume[eid] = volume
        # The task may already have finished: Home Assistant starts tasks eagerly.
        task = self._volume_tasks.get(eid)
        if task is None or task.done():
            self._volume_tasks[eid] = self._spawn(
                self._async_push_volume(eid), "volume"
            )

    async def _async_apply_membership(self, eid: str, source: str | None) -> None:
        members = self._anchor_members()
        try:
            if source in self._leaders():
                if eid in members:
                    return
                await self.hass.services.async_call(
                    MEDIA_PLAYER_DOMAIN,
                    SERVICE_JOIN,
                    {
                        ATTR_ENTITY_ID: self.anchor,
                        ATTR_GROUP_MEMBERS: sorted(members | {eid}),
                    },
                    blocking=True,
                )
            elif source is None:
                if eid not in members:
                    return
                await self.hass.services.async_call(
                    MEDIA_PLAYER_DOMAIN,
                    SERVICE_UNJOIN,
                    {ATTR_ENTITY_ID: eid},
                    blocking=True,
                )
            else:
                _LOGGER.debug(
                    "%s was grouped with %s, which is not the configured Caldera node",
                    eid,
                    source,
                )
                return
        except HomeAssistantError as err:
            _LOGGER.warning(
                "Could not %s %s: %s",
                "group" if source else "ungroup",
                eid,
                err,
            )
            self._membership_settle.pop(eid, None)
            await self._async_sync_membership(eid)
            return
        # Whatever the player ends up doing, show it in Plexamp once it settles.
        self._membership_settle[eid] = time.monotonic() + MEMBERSHIP_SETTLE_SECONDS
        self._resync_later(eid, "membership", MEMBERSHIP_SETTLE_SECONDS)

    async def _async_push_volume(self, eid: str) -> None:
        while eid in self._pending_volume:
            volume = self._pending_volume.pop(eid)
            try:
                await self.hass.services.async_call(
                    MEDIA_PLAYER_DOMAIN,
                    SERVICE_VOLUME_SET,
                    {ATTR_ENTITY_ID: eid, ATTR_MEDIA_VOLUME_LEVEL: volume / 100},
                    blocking=True,
                )
            except HomeAssistantError as err:
                _LOGGER.warning("Could not set the volume of %s: %s", eid, err)
            self._volume_settle[eid] = time.monotonic() + VOLUME_SETTLE_SECONDS
        # Show what the player settled on (it may limit the volume).
        self._resync_later(eid, "volume", VOLUME_SETTLE_SECONDS)

    # ------------------------------------------------------------------ HA → mesh
    @callback
    def _async_state_changed(self, event: Event[EventStateChangedData]) -> None:
        eid = event.data["entity_id"]
        if eid == self.anchor:
            for room_eid in self.room_entities:
                self._spawn(self._async_sync_membership(room_eid), "sync membership")
        if eid in self.rooms:  # the anchor too: its volume and availability
            self._spawn(self._async_sync_room(eid), "sync room")

    async def _async_sync_room(self, eid: str) -> None:
        state = self.hass.states.get(eid)
        available = state is not None and state.state != STATE_UNAVAILABLE
        await self.rooms[eid].set_available(available)
        if available:
            await self._async_sync_volume(eid)
            await self._async_sync_membership(eid)

    async def _async_sync_volume(self, eid: str) -> None:
        if eid in self._pending_volume or time.monotonic() < self._volume_settle.get(
            eid, 0
        ):
            return
        state = self.hass.states.get(eid)
        level = state.attributes.get(ATTR_MEDIA_VOLUME_LEVEL) if state else None
        if isinstance(level, (int, float)):
            await self.rooms[eid].set_volume(round(level * 100))

    async def _async_sync_membership(self, eid: str) -> None:
        if eid == self.anchor or time.monotonic() < self._membership_settle.get(eid, 0):
            return
        room = self.rooms[eid]
        if not room.available or self.anchor_room is None:
            return
        grouped = eid in self._anchor_members()
        leaders = self._leaders()
        if grouped and room.membership not in leaders:
            # Grouped in Home Assistant: join the anchor's group in Plexamp.
            await room.join(self.anchor_room.uuid)
        elif not grouped and room.membership in leaders:
            await room.leave()

    # ------------------------------------------------------------------ diagnostics
    def diagnostics(self) -> dict[str, Any]:
        """Return the bridge's view, for the diagnostics download."""
        return {
            "node_uuid": self.node_uuid,
            "anchor": self.anchor,
            "anchor_room": self.anchor_room.uuid if self.anchor_room else None,
            "anchor_members": sorted(self._anchor_members()),
            "rooms": {eid: room.uuid for eid, room in self.rooms.items()},
            "host": self.host.diagnostics() if self.host else None,
        }
