"""Config flow for Caldera Bridge."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components import network
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.components.media_player.const import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import ATTR_SUPPORTED_FEATURES, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector
import voluptuous as vol

from .const import (
    CONF_ANCHOR,
    CONF_IDENTITIES,
    CONF_LEVELLING,
    CONF_MODE,
    CONF_NODE_NAME,
    CONF_NODE_UUID,
    CONF_QUALITY,
    CONF_ROOMS,
    CONF_STREAM_PORT,
    DEFAULT_STREAM_PORT,
    DISCOVERY_SECONDS,
    DOMAIN,
    MODE_DIRECT,
    MODE_NODE,
    QUALITY_CD,
    QUALITY_HIGH,
    QUALITY_ORIGINAL,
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


def validate_direct(hass: HomeAssistant, rooms: list[str]) -> dict[str, str]:
    """Return form errors for the speakers to play on directly."""
    if not rooms:
        return {CONF_ROOMS: "no_rooms"}
    for eid in rooms:
        state = hass.states.get(eid)
        if state is None or state.state == STATE_UNAVAILABLE:
            continue  # it cannot tell now what it supports
        features = state.attributes.get(ATTR_SUPPORTED_FEATURES, 0)
        if not features & MediaPlayerEntityFeature.PLAY_MEDIA:
            return {CONF_ROOMS: "cannot_play"}
    return {}


def direct_schema() -> vol.Schema:
    """Return the fields for playing directly."""
    return vol.Schema(
        {
            vol.Required(CONF_ROOMS): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=MEDIA_PLAYER_DOMAIN, multiple=True)
            ),
            vol.Required(CONF_QUALITY, default=QUALITY_CD): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[QUALITY_CD, QUALITY_HIGH, QUALITY_ORIGINAL],
                    mode=selector.SelectSelectorMode.LIST,
                    translation_key=CONF_QUALITY,
                )
            ),
            vol.Required(CONF_LEVELLING, default=False): selector.BooleanSelector(),
            vol.Required(CONF_STREAM_PORT, default=DEFAULT_STREAM_PORT): vol.All(
                selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1024, max=65535, mode=selector.NumberSelectorMode.BOX
                    )
                ),
                vol.Coerce(int),
            ),
        }
    )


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
    """Choose how to play, then the speakers to offer in Plexamp."""

    VERSION = 1

    def __init__(self) -> None:
        """Start with no nodes found."""
        self._nodes: dict[str, dict[str, Any]] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask how to play."""
        return self.async_show_menu(
            step_id="user", menu_options=[MODE_DIRECT, MODE_NODE]
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask again how to play; the speakers keep their identities."""
        return self.async_show_menu(
            step_id="reconfigure", menu_options=[MODE_DIRECT, MODE_NODE]
        )

    def _previous_options(self) -> dict[str, Any]:
        if self.source == SOURCE_RECONFIGURE:
            return dict(self._get_reconfigure_entry().options)
        return {}

    async def _async_finish(
        self, unique_id: str, title: str, data: dict[str, Any], options: dict[str, Any]
    ) -> ConfigFlowResult:
        """Create the entry, or change the one being reconfigured."""
        await self.async_set_unique_id(unique_id)
        if self.source != SOURCE_RECONFIGURE:
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title=title, data={**data, CONF_IDENTITIES: {}}, options=options
            )
        entry = self._get_reconfigure_entry()
        # A running entry reloads itself when it is updated.
        self.hass.config_entries.async_update_entry(
            entry,
            unique_id=unique_id,
            title=title,
            data={**data, CONF_IDENTITIES: entry.data.get(CONF_IDENTITIES, {})},
            options=options,
        )
        if entry.state is not ConfigEntryState.LOADED:
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(reason="reconfigure_successful")

    async def async_step_direct(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the speakers to play on."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = validate_direct(self.hass, user_input[CONF_ROOMS])
            if not errors:
                return await self._async_finish(
                    f"{DOMAIN}_{MODE_DIRECT}",
                    "Caldera Bridge",
                    {CONF_MODE: MODE_DIRECT},
                    user_input,
                )
        return self.async_show_form(
            step_id="direct",
            data_schema=self.add_suggested_values_to_schema(
                direct_schema(), user_input or self._previous_options()
            ),
            errors=errors,
        )

    async def async_step_node(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Listen for Caldera nodes; submitting the form listens again."""
        nodes = await async_discover_nodes(self.hass)
        if nodes:
            self._nodes = {node["uuid"]: node for node in nodes}
            return await self.async_step_players()
        return self.async_show_form(step_id="node", errors={"base": "no_nodes_found"})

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
                return await self._async_finish(
                    node["uuid"],
                    node["name"],
                    {
                        CONF_MODE: MODE_NODE,
                        CONF_NODE_UUID: node["uuid"],
                        CONF_NODE_NAME: node["name"],
                    },
                    {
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
        suggested = user_input or {
            CONF_NODE_UUID: next(iter(self._nodes)),
            **self._previous_options(),
        }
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
    """Change the speakers, and with a Caldera node the anchor."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the fields for the way this entry plays."""
        if self.config_entry.data.get(CONF_MODE) == MODE_DIRECT:
            return await self.async_step_direct()
        return await self.async_step_players(user_input)

    async def async_step_direct(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the speakers to play on."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = validate_direct(self.hass, user_input[CONF_ROOMS])
            if not errors:
                return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="direct",
            data_schema=self.add_suggested_values_to_schema(
                direct_schema(), user_input or dict(self.config_entry.options)
            ),
            errors=errors,
        )

    async def async_step_players(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the anchor and the speakers."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = validate_rooms(
                self.hass, user_input[CONF_ANCHOR], user_input[CONF_ROOMS]
            )
            if not errors:
                return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="players",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(players_schema()),
                user_input or dict(self.config_entry.options),
            ),
            errors=errors,
        )
