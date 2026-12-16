"""Shared fixtures."""

from __future__ import annotations

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.caldera_bridge.const import (
    CONF_ANCHOR,
    CONF_IDENTITIES,
    CONF_NODE_NAME,
    CONF_NODE_UUID,
    CONF_ROOMS,
    DOMAIN,
)

NODE_UUID = "7089fde1-aea5-4894-98a5-71210ce866b9"
ANCHOR = "media_player.c700"
KITCHEN = "media_player.kitchen"
OFFICE = "media_player.office"


@pytest.fixture
def entry() -> MockConfigEntry:
    """Return a config entry with two rooms."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="C700 Stereo Caldera",
        unique_id=NODE_UUID,
        data={
            CONF_NODE_UUID: NODE_UUID,
            CONF_NODE_NAME: "C700 Stereo Caldera",
            CONF_IDENTITIES: {},
        },
        options={CONF_ANCHOR: ANCHOR, CONF_ROOMS: [KITCHEN, OFFICE]},
    )
