"""Tests for the config and options flows."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.caldera_bridge.const import (
    CONF_ANCHOR,
    CONF_IDENTITIES,
    CONF_LEVELLING,
    CONF_MODE,
    CONF_NODE_NAME,
    CONF_NODE_UUID,
    CONF_QUALITY,
    CONF_ROOMS,
    CONF_STREAM_PORT,
    DOMAIN,
    MODE_DIRECT,
    MODE_NODE,
    QUALITY_CD,
    QUALITY_ORIGINAL,
)

from .conftest import ANCHOR, KITCHEN, NODE_UUID, OFFICE

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

NODE = {
    "uuid": NODE_UUID,
    "name": "C700 Stereo Caldera",
    "ip": "192.0.2.100",
    "mesh_port": 1998,
    "companion_port": 32500,
    "addresses": [],
}
DISCOVER = "custom_components.caldera_bridge.config_flow.async_discover_nodes"
SETUP = "custom_components.caldera_bridge.async_setup_entry"


@pytest.fixture(autouse=True)
def players(hass: HomeAssistant) -> None:
    """Create an anchor that can group, and two speakers."""
    hass.states.async_set(
        ANCHOR, "idle", {"supported_features": MediaPlayerEntityFeature.GROUPING}
    )
    hass.states.async_set(KITCHEN, "idle", {"supported_features": 0})
    hass.states.async_set(OFFICE, "idle", {"supported_features": 0})


async def test_full_flow(hass: HomeAssistant) -> None:
    """No node at first; listening again finds one; the speakers are checked."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    with patch(DISCOVER, AsyncMock(return_value=[])):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": MODE_NODE}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "no_nodes_found"}

    with patch(DISCOVER, AsyncMock(return_value=[NODE])):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "players"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_NODE_UUID: NODE_UUID, CONF_ANCHOR: KITCHEN, CONF_ROOMS: [OFFICE]},
    )
    assert result["errors"] == {CONF_ANCHOR: "anchor_not_groupable"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_NODE_UUID: NODE_UUID, CONF_ANCHOR: ANCHOR, CONF_ROOMS: [ANCHOR, KITCHEN]},
    )
    assert result["errors"] == {CONF_ROOMS: "anchor_in_rooms"}

    with patch(SETUP, AsyncMock(return_value=True)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_NODE_UUID: NODE_UUID,
                CONF_ANCHOR: ANCHOR,
                CONF_ROOMS: [KITCHEN, OFFICE],
            },
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "C700 Stereo Caldera"
    assert result["data"][CONF_MODE] == MODE_NODE
    assert result["data"][CONF_NODE_UUID] == NODE_UUID
    assert result["data"][CONF_NODE_NAME] == "C700 Stereo Caldera"
    assert result["options"] == {CONF_ANCHOR: ANCHOR, CONF_ROOMS: [KITCHEN, OFFICE]}
    assert result["result"].unique_id == NODE_UUID


async def test_single_instance(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Only one bridge can be set up."""
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


async def test_options_flow(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """The rooms can be changed; an empty choice is refused."""
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "players"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_ANCHOR: ANCHOR, CONF_ROOMS: []}
    )
    assert result["errors"] == {CONF_ROOMS: "no_rooms"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_ANCHOR: ANCHOR, CONF_ROOMS: [KITCHEN]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_ANCHOR: ANCHOR, CONF_ROOMS: [KITCHEN]}


async def test_direct_flow(hass: HomeAssistant) -> None:
    """Playing directly only asks for speakers that can play a stream."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": MODE_DIRECT}
    )
    assert result["step_id"] == "direct"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ROOMS: [KITCHEN], CONF_STREAM_PORT: 8099}
    )
    assert result["errors"] == {CONF_ROOMS: "cannot_play"}

    features = {"supported_features": MediaPlayerEntityFeature.PLAY_MEDIA}
    hass.states.async_set(KITCHEN, "idle", features)
    with patch(SETUP, AsyncMock(return_value=True)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ROOMS: [KITCHEN], CONF_STREAM_PORT: 8099}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_MODE: MODE_DIRECT, CONF_IDENTITIES: {}}
    assert result["options"] == {
        CONF_ROOMS: [KITCHEN],
        CONF_QUALITY: QUALITY_CD,
        CONF_LEVELLING: False,
        CONF_STREAM_PORT: 8099,
    }
    entry = result["result"]

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "direct"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_ROOMS: [], CONF_STREAM_PORT: 8099}
    )
    assert result["errors"] == {CONF_ROOMS: "no_rooms"}
    changed = {
        CONF_ROOMS: [KITCHEN],
        CONF_QUALITY: QUALITY_ORIGINAL,
        CONF_LEVELLING: True,
        CONF_STREAM_PORT: 8099,
    }
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], changed
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == changed


async def test_switching_keeps_identities(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Reconfiguring from a node to direct keeps the speakers known to Plexamp."""
    identities = {KITCHEN: {"uuid": "kept"}}
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_IDENTITIES: identities}
    )
    features = {"supported_features": MediaPlayerEntityFeature.PLAY_MEDIA}
    hass.states.async_set(KITCHEN, "idle", features)
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.MENU
    with patch(SETUP, AsyncMock(return_value=True)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": MODE_DIRECT}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ROOMS: [KITCHEN], CONF_STREAM_PORT: 8099}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {CONF_MODE: MODE_DIRECT, CONF_IDENTITIES: identities}
    assert entry.options == {
        CONF_ROOMS: [KITCHEN],
        CONF_QUALITY: QUALITY_CD,
        CONF_LEVELLING: False,
        CONF_STREAM_PORT: 8099,
    }
