"""Tests for playing directly: a real mesh host on loopback, mocked media players."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
import ipaddress
from pathlib import Path
import shutil
import socket
from unittest.mock import patch
from urllib.parse import urlencode

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.caldera_bridge.bridge import Bridge
from custom_components.caldera_bridge.const import (
    CONF_IDENTITIES,
    CONF_LEVELLING,
    CONF_MODE,
    CONF_QUALITY,
    CONF_ROOMS,
    CONF_STREAM_PORT,
    DOMAIN,
    MODE_DIRECT,
    QUALITY_HIGH,
    QUALITY_ORIGINAL,
)
from custom_components.caldera_bridge.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.caldera_bridge.direct import DirectBridge
from custom_components.caldera_bridge.snapjack import MeshHost
from custom_components.caldera_bridge.snapjack.playback import Format
from custom_components.caldera_bridge.snapjack.proxy import http_get

from .conftest import KITCHEN, OFFICE
from .test_dev_probes import TOKEN, FakePlex, SilentSpeaker, tone
from .test_snapjack import LOOPBACK, free_port, wait_for

pytestmark = [
    pytest.mark.usefixtures("enable_custom_integrations"),
    pytest.mark.skipif(
        shutil.which("ffmpeg") is None, reason="ffmpeg is not installed"
    ),
]


class Speakers:
    """Two media players that fetch what they are told to play, and can group."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.calls: list[tuple[str, str]] = []
        self.sound = {KITCHEN: SilentSpeaker(), OFFICE: SilentSpeaker()}
        self.groups: dict[str, list[str]] = {KITCHEN: [], OFFICE: []}
        self.fail = False
        self.extra: dict | None = None
        for service in (
            *("play_media", "media_pause", "media_play", "media_stop"),
            *("join", "unjoin", "volume_set"),
        ):
            hass.services.async_register("media_player", service, self.handle)
        for eid in self.sound:
            self.set(eid, "idle")

    def set(self, eid: str, state: str) -> None:
        self.hass.states.async_set(
            eid,
            state,
            {
                "friendly_name": eid.split(".")[1].title(),
                "volume_level": 0.3,
                "group_members": self.groups[eid],
            },
        )

    def group(self, members: list[str]) -> None:
        for eid in self.groups:
            self.groups[eid] = members if eid in members else []
            self.set(eid, "idle")

    async def handle(self, call: ServiceCall) -> None:
        eid = call.data["entity_id"]
        self.calls.append((call.service, eid))
        if self.fail:
            raise HomeAssistantError("the speaker did not answer")
        if call.service == "play_media":
            self.extra = call.data["extra"]
            await self.sound[eid].play(call.data["media_content_id"])
            self.set(eid, "playing")
        elif call.service == "media_stop":
            await self.sound[eid].stop()
            self.set(eid, "idle")
        elif call.service == "join":
            self.group([eid, *call.data["group_members"]])
        elif call.service == "unjoin":
            self.group([])


@pytest.fixture
async def speakers(hass: HomeAssistant, socket_enabled) -> AsyncIterator[Speakers]:
    """Create the media players."""
    speakers = Speakers(hass)
    yield speakers
    for sound in speakers.sound.values():
        await sound.stop()


@pytest.fixture
def direct_entry(hass: HomeAssistant, speakers) -> Iterator[MockConfigEntry]:
    """Create an entry that plays directly, on loopback."""
    identities = {
        eid: {
            "uuid": eid,
            "machine_id": f"caldera-{n}",
            "mesh_port": free_port(),
            "companion_port": free_port(),
        }
        for n, eid in enumerate((KITCHEN, OFFICE))
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MODE: MODE_DIRECT, CONF_IDENTITIES: identities},
        options={CONF_ROOMS: [KITCHEN, OFFICE], CONF_STREAM_PORT: free_port()},
    )
    entry.add_to_hass(hass)

    def create_host(self, cfg) -> MeshHost:
        cfg.enable_beacon = cfg.enable_gdm = False
        return MeshHost(cfg, listener=self)

    with (
        patch.object(Bridge, "_create_host", create_host),
        patch(
            "custom_components.caldera_bridge.bridge.async_local_address",
            return_value=(LOOPBACK, [ipaddress.ip_network("127.0.0.0/8")]),
        ),
    ):
        yield entry


@pytest.fixture
async def bridge(hass: HomeAssistant, direct_entry) -> AsyncIterator[DirectBridge]:
    """Set up the entry."""
    assert await hass.config_entries.async_setup(direct_entry.entry_id)
    yield direct_entry.runtime_data
    folder = Path(direct_entry.runtime_data.playback.folder)
    assert await hass.config_entries.async_unload(direct_entry.entry_id)
    assert not await asyncio.to_thread(folder.exists)


@pytest.fixture
async def plex(socket_enabled, tmp_path) -> AsyncIterator[FakePlex]:
    """Run a stand-in Plex server."""
    plex = FakePlex(tone(tmp_path / "a.flac", 20).read_bytes())
    server = await asyncio.start_server(plex.serve, LOOPBACK, 0)
    plex.port = server.sockets[0].getsockname()[1]
    yield plex
    server.close()


async def send(bridge: DirectBridge, eid: str, command: str, **query: str) -> None:
    """Send a command to a room as Plexamp does."""
    port = bridge.rooms[eid].config.companion_port
    target = f"/player/playback/{command}?{urlencode(query)}"
    assert (await http_get(LOOPBACK, port, target, {})).status == "200 OK"


async def cast(bridge: DirectBridge, plex: FakePlex, eid: str) -> None:
    """Cast the queue to a room and wait until it plays."""
    await send(
        bridge,
        eid,
        "createPlayQueue",
        uri="server://abc/x",
        key="/library/metadata/2",
        token=TOKEN,
        protocol="http",
        address=LOOPBACK,
        port=str(plex.port),
        machineIdentifier="abc",
    )
    await wait_for(lambda: bridge.rooms[eid].player.state == "playing")


async def test_cast(hass: HomeAssistant, bridge, speakers, plex) -> None:
    """A cast plays on the media player and is reported to Plex."""
    await cast(bridge, plex, KITCHEN)
    assert speakers.calls == [("play_media", KITCHEN)]
    assert speakers.extra == {"title": "Plexamp"}
    await wait_for(lambda: speakers.sound[KITCHEN].received > 0)
    await wait_for(lambda: bool(plex.reports))
    assert plex.reports[0]["ratingKey"] == "2"

    await send(bridge, KITCHEN, "pause")
    await wait_for(lambda: ("media_pause", KITCHEN) in speakers.calls)
    await send(bridge, KITCHEN, "play")
    await wait_for(lambda: ("media_play", KITCHEN) in speakers.calls)

    diagnostics = await async_get_config_entry_diagnostics(hass, bridge.entry)
    assert diagnostics["bridge"]["rooms"][KITCHEN]["tracks"] == 3
    assert TOKEN not in str(diagnostics)


async def test_quality(hass: HomeAssistant, direct_entry) -> None:
    """CD quality is used unless another is chosen; older entries have no choice."""
    assert await hass.config_entries.async_setup(direct_entry.entry_id)
    server = direct_entry.runtime_data.playback.server
    assert (server.fmt, server.original) == (Format(44100, 16), False)
    assert server.level is False
    for quality, fmt, original in (
        (QUALITY_HIGH, Format(96000, 24), False),
        (QUALITY_ORIGINAL, Format(44100, 16), True),
    ):
        options = {**direct_entry.options, CONF_QUALITY: quality}
        hass.config_entries.async_update_entry(direct_entry, options=options)
        await hass.async_block_till_done()
        server = direct_entry.runtime_data.playback.server
        assert (server.fmt, server.original) == (fmt, original)
    options = {**direct_entry.options, CONF_LEVELLING: True}
    hass.config_entries.async_update_entry(direct_entry, options=options)
    await hass.async_block_till_done()
    assert direct_entry.runtime_data.playback.server.level is True
    assert await hass.config_entries.async_unload(direct_entry.entry_id)


async def test_stream_port_in_use(hass: HomeAssistant, direct_entry, tmp_path) -> None:
    """Setup is tried again later, and leaves nothing behind until then."""
    port = direct_entry.options[CONF_STREAM_PORT]
    with (
        socket.create_server((LOOPBACK, port)),
        patch("tempfile.tempdir", str(tmp_path)),
    ):
        assert not await hass.config_entries.async_setup(direct_entry.entry_id)
    assert direct_entry.state is ConfigEntryState.SETUP_RETRY
    assert not await asyncio.to_thread(lambda: list(tmp_path.iterdir()))
    assert await hass.config_entries.async_reload(direct_entry.entry_id)
    assert await hass.config_entries.async_unload(direct_entry.entry_id)


async def test_any_room_leads(hass: HomeAssistant, bridge, speakers, plex) -> None:
    """Either room leads a group, set from Plexamp or from Home Assistant."""
    kitchen, office = bridge.rooms[KITCHEN], bridge.rooms[OFFICE]
    await cast(bridge, plex, OFFICE)
    await send(
        bridge,
        OFFICE,
        "setSinksForSource",
        source=office.uuid,
        sinks=f"{office.uuid},{kitchen.uuid}",
    )
    await wait_for(lambda: speakers.groups[KITCHEN] == [OFFICE, KITCHEN])
    assert kitchen.membership == office.uuid
    assert office.player.state == "playing"

    await send(
        bridge, OFFICE, "setSinksForSource", source=office.uuid, sinks=office.uuid
    )
    await wait_for(lambda: speakers.groups[KITCHEN] == [])
    bridge._membership_settle.clear()
    speakers.group([KITCHEN, OFFICE])
    await wait_for(lambda: office.membership == kitchen.uuid)
    # Office now plays what Kitchen plays, so its own queue has ended.
    assert office.player.mode == "stopped"
    speakers.group([])
    await wait_for(lambda: office.membership is None)


async def test_cast_to_a_grouped_speaker(bridge, speakers, plex) -> None:
    """Casting to a member of a group takes it out of the group first."""
    speakers.group([OFFICE, KITCHEN])
    await wait_for(lambda: bridge.rooms[KITCHEN].membership == OFFICE)
    await cast(bridge, plex, KITCHEN)
    assert speakers.calls == [("unjoin", KITCHEN), ("play_media", KITCHEN)]
    assert bridge.rooms[KITCHEN].membership is None


async def test_speaker_trouble(bridge, speakers, plex) -> None:
    """A speaker that disappears or fails ends playback, not the bridge."""
    room = bridge.rooms[KITCHEN]
    await cast(bridge, plex, KITCHEN)
    speakers.set(KITCHEN, "unavailable")
    await wait_for(lambda: room.player.mode == "stopped")
    assert not room.available
    speakers.set(KITCHEN, "idle")
    await wait_for(lambda: room.available)

    speakers.fail = True
    await room.player.settle()
    room.player.skip_to(0)
    await wait_for(lambda: room.player.mode == "stopped")
    speakers.fail = False
    await cast(bridge, plex, KITCHEN)
