"""Tests for the bridge between rooms and media players, with a fake mesh host."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import ipaddress
from typing import Any
from unittest.mock import patch

from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
)

from custom_components.caldera_bridge.bridge import Bridge
from custom_components.caldera_bridge.const import CONF_IDENTITIES
from custom_components.caldera_bridge.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.caldera_bridge.snapjack import HostConfig, RoomConfig
from custom_components.caldera_bridge.snapjack.identity import new_identities

from .conftest import ANCHOR, KITCHEN, NODE_UUID, OFFICE

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


class FakeRoom:
    """Records what the bridge asks of a room."""

    def __init__(self, config: RoomConfig) -> None:
        self.config, self.uuid, self.name = config, config.uuid, config.name
        self.membership: str | None = None
        self.available = True
        self.volume = 100
        self.calls: list[tuple[str, Any]] = []

    async def set_volume(self, volume: int) -> None:
        self.calls.append(("set_volume", volume))
        self.volume = volume

    async def join(self, source: str) -> None:
        self.calls.append(("join", source))
        self.membership = source

    async def leave(self) -> None:
        self.calls.append(("leave", None))
        self.membership = None

    async def set_available(self, available: bool) -> None:
        if available != self.available:
            self.calls.append(("available", available))
        self.available = available


class FakeHost:
    """Stands in for MeshHost; the bridge is its listener."""

    def __init__(self, cfg: HostConfig, listener: Any) -> None:
        self.cfg, self.listener = cfg, listener
        self.rooms: dict[str, FakeRoom] = {}
        self.running = False

    def add_room(self, config: RoomConfig) -> FakeRoom:
        room = FakeRoom(config)
        self.rooms[room.uuid] = room
        return room

    async def start(self) -> None:
        self.running = True

    async def stop(self) -> None:
        self.running = False

    def diagnostics(self) -> dict[str, Any]:
        return {"ip": self.cfg.ip, "rooms": [r.name for r in self.rooms.values()]}


def set_anchor(hass: HomeAssistant, members: list[str]) -> None:
    """Set the anchor's state with the given group members."""
    hass.states.async_set(
        ANCHOR,
        "playing",
        {
            "supported_features": MediaPlayerEntityFeature.GROUPING,
            "group_members": [ANCHOR, *members],
        },
    )


def set_player(
    hass: HomeAssistant, eid: str, volume: float, state: str = "idle"
) -> None:
    """Set a room player's state."""
    hass.states.async_set(
        eid, state, {"friendly_name": eid.split(".")[1].title(), "volume_level": volume}
    )


@pytest.fixture
async def bridge(hass: HomeAssistant, entry: MockConfigEntry) -> AsyncIterator[Bridge]:
    """Set up the entry with a fake host and two speakers."""
    set_anchor(hass, [])
    set_player(hass, KITCHEN, 0.3)
    set_player(hass, OFFICE, 0.5)
    entry.add_to_hass(hass)
    with (
        patch.object(Bridge, "_create_host", lambda self, cfg: FakeHost(cfg, self)),
        patch(
            "custom_components.caldera_bridge.bridge.async_local_address",
            return_value=("192.0.2.10", [ipaddress.ip_network("192.0.2.0/24")]),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry.runtime_data
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


def room(bridge: Bridge, eid: str) -> FakeRoom:
    """Return the fake room of a player."""
    return bridge.rooms[eid]  # type: ignore[return-value]


async def test_setup_gives_each_player_a_stable_identity(
    hass: HomeAssistant, bridge: Bridge, entry: MockConfigEntry
) -> None:
    """Identities are stored, rooms are named after the players and synced."""
    identities = entry.data[CONF_IDENTITIES]
    assert [identities[e]["mesh_port"] for e in (KITCHEN, OFFICE)] == [1998, 1999]
    assert [identities[e]["companion_port"] for e in (KITCHEN, OFFICE)] == [
        32500,
        32501,
    ]
    assert room(bridge, KITCHEN).name == "Kitchen"
    assert room(bridge, KITCHEN).uuid == identities[KITCHEN]["uuid"]
    assert room(bridge, KITCHEN).calls == [("set_volume", 30)]
    # The anchor gets a room too, after the others, playing through the node.
    assert identities[ANCHOR]["mesh_port"] == 2000
    assert bridge.anchor_room is room(bridge, ANCHOR)
    assert bridge.anchor_room.config.upstream.uuid == NODE_UUID
    assert room(bridge, KITCHEN).config.upstream is None
    assert bridge.host.running


def test_new_identities_keep_existing_ports() -> None:
    """A new player takes the first free ports; known players keep theirs."""
    known = {
        KITCHEN: {
            "uuid": "u",
            "machine_id": "m",
            "mesh_port": 1998,
            "companion_port": 32500,
        }
    }
    out = new_identities(known, [OFFICE, KITCHEN])
    assert out[KITCHEN] == known[KITCHEN]
    assert (out[OFFICE]["mesh_port"], out[OFFICE]["companion_port"]) == (1999, 32501)
    assert out[OFFICE]["machine_id"].startswith("caldera-")


async def test_plexamp_grouping_joins_the_anchor(
    hass: HomeAssistant, bridge: Bridge
) -> None:
    """Ticking a room in Plexamp joins its player to the anchor, keeping the others."""
    set_anchor(hass, [OFFICE])
    await hass.async_block_till_done()
    joins = async_mock_service(hass, "media_player", "join")
    kitchen = room(bridge, KITCHEN)
    kitchen.membership = NODE_UUID
    bridge.on_membership(kitchen, NODE_UUID)
    await hass.async_block_till_done()
    assert len(joins) == 1
    assert joins[0].data == {"entity_id": ANCHOR, "group_members": [KITCHEN, OFFICE]}


async def test_plexamp_ungrouping_unjoins(hass: HomeAssistant, bridge: Bridge) -> None:
    """Unticking a room unjoins its player, only if it is in the anchor's group."""
    unjoins = async_mock_service(hass, "media_player", "unjoin")
    bridge.on_membership(room(bridge, OFFICE), None)
    await hass.async_block_till_done()
    assert unjoins == []

    set_anchor(hass, [KITCHEN])
    await hass.async_block_till_done()
    bridge.on_membership(room(bridge, KITCHEN), None)
    await hass.async_block_till_done()
    assert [c.data for c in unjoins] == [{"entity_id": KITCHEN}]


async def test_plexamp_volume_latest_wins(hass: HomeAssistant, bridge: Bridge) -> None:
    """A dragged slider sets the player's volume; stale steps are skipped."""
    volume_sets: list[ServiceCall] = []
    release = asyncio.Event()

    async def slow_volume_set(call: ServiceCall) -> None:
        volume_sets.append(call)
        await release.wait()  # a speaker takes a while to answer

    hass.services.async_register("media_player", "volume_set", slow_volume_set)
    kitchen = room(bridge, KITCHEN)
    for value in (92, 67, 39):
        bridge.on_volume(kitchen, value)
        await asyncio.sleep(0)
    release.set()
    await hass.async_block_till_done()
    # The first step goes out at once; the steps that arrive meanwhile collapse
    # into the latest one.
    assert [c.data["volume_level"] for c in volume_sets] == [0.92, 0.39]


async def test_home_assistant_group_moves_the_room(
    hass: HomeAssistant, bridge: Bridge
) -> None:
    """Grouping a player with the anchor in Home Assistant groups the room."""
    kitchen = room(bridge, KITCHEN)
    set_anchor(hass, [KITCHEN])
    await hass.async_block_till_done()
    # It joins the anchor's room, which leads the groups in Plexamp.
    assert ("join", bridge.anchor_room.uuid) in kitchen.calls
    assert room(bridge, OFFICE).membership is None

    set_anchor(hass, [])
    await hass.async_block_till_done()
    assert kitchen.calls[-1] == ("leave", None)


async def test_no_echo_while_a_plexamp_change_settles(
    hass: HomeAssistant, bridge: Bridge
) -> None:
    """Right after Plexamp groups a room, a stale anchor state does not undo it."""
    async_mock_service(hass, "media_player", "join")
    kitchen = room(bridge, KITCHEN)
    kitchen.membership = NODE_UUID
    bridge.on_membership(kitchen, NODE_UUID)
    set_anchor(hass, [])  # the speaker has not regrouped yet
    await hass.async_block_till_done()
    assert ("leave", None) not in kitchen.calls

    volume_sets = async_mock_service(hass, "media_player", "volume_set")
    bridge.on_volume(kitchen, 40)
    set_player(hass, KITCHEN, 0.9)  # an older volume reported mid-drag
    await hass.async_block_till_done()
    assert ("set_volume", 90) not in kitchen.calls
    assert volume_sets[-1].data["volume_level"] == 0.4


async def test_player_volume_and_availability(
    hass: HomeAssistant, bridge: Bridge
) -> None:
    """The player's volume and availability follow into the room."""
    office = room(bridge, OFFICE)
    set_player(hass, OFFICE, 0.25)
    await hass.async_block_till_done()
    assert office.calls[-1] == ("set_volume", 25)

    set_player(hass, OFFICE, 0.25, state="unavailable")
    await hass.async_block_till_done()
    assert office.calls[-1] == ("available", False)


async def test_unload_and_diagnostics(
    hass: HomeAssistant, bridge: Bridge, entry: MockConfigEntry
) -> None:
    """Diagnostics redact addresses; unloading stops the host."""
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["bridge"]["anchor"] == ANCHOR
    assert diag["bridge"]["host"]["ip"] == "**REDACTED**"
    assert entry.state is ConfigEntryState.LOADED
    host = bridge.host
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not host.running
    assert await hass.config_entries.async_setup(entry.entry_id)  # for the fixture


async def test_grouping_under_the_anchor_room(
    hass: HomeAssistant, bridge: Bridge
) -> None:
    """Ticking a room in the anchor room's group joins it; the anchor never moves."""
    joins = async_mock_service(hass, "media_player", "join")
    unjoins = async_mock_service(hass, "media_player", "unjoin")
    office = room(bridge, OFFICE)
    office.membership = bridge.anchor_room.uuid
    bridge.on_membership(office, bridge.anchor_room.uuid)
    await hass.async_block_till_done()
    assert [c.data for c in joins] == [{"entity_id": ANCHOR, "group_members": [OFFICE]}]

    bridge.on_membership(bridge.anchor_room, NODE_UUID)
    await hass.async_block_till_done()
    assert len(joins) == 1
    assert unjoins == []


async def test_anchor_volume_both_ways(hass: HomeAssistant, bridge: Bridge) -> None:
    """The anchor room's slider is the anchor's volume, and follows it."""
    volume_sets = async_mock_service(hass, "media_player", "volume_set")
    bridge.on_volume(bridge.anchor_room, 35)
    await hass.async_block_till_done()
    assert volume_sets[-1].data == {"entity_id": ANCHOR, "volume_level": 0.35}

    # Past the settle time; the state change may be handled as soon as it is set.
    bridge._volume_settle.clear()
    hass.states.async_set(
        ANCHOR,
        "playing",
        {
            "supported_features": MediaPlayerEntityFeature.GROUPING,
            "group_members": [ANCHOR],
            "volume_level": 0.6,
        },
    )
    await hass.async_block_till_done()
    assert room(bridge, ANCHOR).calls[-1] == ("set_volume", 60)
