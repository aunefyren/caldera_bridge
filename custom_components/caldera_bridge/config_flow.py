"""Config flow for Caldera Bridge."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components import network
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.components.media_player.const import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import ATTR_SUPPORTED_FEATURES
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector
import voluptuous as vol

from .const import (
    CONF_ANCHOR,
    CONF_IDENTITIES,
    CONF_NODE_NAME,
    CONF_NODE_UUID,
    CONF_ROOMS,
    DISCOVERY_SECONDS,
    DOMAIN,
)
from .snapjack import discover

_LOGGER = logging.getLogger(__name__)


async def async_discover_nodes(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Listen for Caldera beacons and return the nodes heard."""
    ip = await network.async_get_source_ip(hass)
    try:
        return await discover(ip, DISCOVERY_SECONDS)
    except OSError as err:
        _LOGGER.warning("Could not listen for Caldera nodes: %s", err)
        return []


def validate_rooms(
    hass: HomeAssistant, anchor: str, rooms: list[str]
) -> dict[str, str]:
    """Return form errors for the chosen anchor and rooms."""
    if not rooms:
        return {CONF_ROOMS: "no_rooms"}
    if anchor in rooms:
        return {CONF_ROOMS: "anchor_in_rooms"}
    state = hass.states.get(anchor)
    features = state.attributes.get(ATTR_SUPPORTED_FEATURES, 0) if state else 0
    if not features & MediaPlayerEntityFeature.GROUPING:
        return {CONF_ANCHOR: "anchor_not_groupable"}
    return {}


def players_schema() -> dict[Any, Any]:
    """Return the anchor and rooms fields."""
    return {
        vol.Required(CONF_ANCHOR): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=MEDIA_PLAYER_DOMAIN)
        ),
        vol.Required(CONF_ROOMS): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=MEDIA_PLAYER_DOMAIN, multiple=True)
        ),
    }


class CalderaBridgeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Find a Caldera node, then choose the speakers to offer in Plexamp."""

    VERSION = 1

    def __init__(self) -> None:
        """Start with no nodes found."""
        self._nodes: dict[str, dict[str, Any]] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Listen for Caldera nodes; submitting the form listens again."""
        nodes = await async_discover_nodes(self.hass)
        if nodes:
            self._nodes = {node["uuid"]: node for node in nodes}
            return await self.async_step_players()
        return self.async_show_form(step_id="user", errors={"base": "no_nodes_found"})

    async def async_step_players(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the node, the speaker that plays it, and the rooms."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = validate_rooms(
                self.hass, user_input[CONF_ANCHOR], user_input[CONF_ROOMS]
            )
            if not errors:
                node = self._nodes[user_input[CONF_NODE_UUID]]
                await self.async_set_unique_id(node["uuid"])
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=node["name"],
                    data={
                        CONF_NODE_UUID: node["uuid"],
                        CONF_NODE_NAME: node["name"],
                        CONF_IDENTITIES: {},
                    },
                    options={
                        CONF_ANCHOR: user_input[CONF_ANCHOR],
                        CONF_ROOMS: user_input[CONF_ROOMS],
                    },
                )
        schema = vol.Schema(
            {
                vol.Required(CONF_NODE_UUID): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(
                                value=uuid, label=f"{node['name']} ({node['ip']})"
                            )
                            for uuid, node in self._nodes.items()
                        ],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                **players_schema(),
            }
        )
        suggested = user_input or {CONF_NODE_UUID: next(iter(self._nodes))}
        return self.async_show_form(
            step_id="players",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return CalderaBridgeOptionsFlow()


class CalderaBridgeOptionsFlow(OptionsFlow):
    """Change the anchor and the rooms."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the speakers."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = validate_rooms(
                self.hass, user_input[CONF_ANCHOR], user_input[CONF_ROOMS]
            )
            if not errors:
                return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(players_schema()),
                user_input or dict(self.config_entry.options),
            ),
            errors=errors,
        )
