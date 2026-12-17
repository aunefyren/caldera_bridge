"""Caldera Bridge: play to and group Home Assistant speakers in Plexamp."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .bridge import Bridge
from .const import CONF_MODE, MODE_DIRECT
from .direct import DirectBridge

type CalderaBridgeConfigEntry = ConfigEntry[Bridge]


async def async_setup_entry(
    hass: HomeAssistant, entry: CalderaBridgeConfigEntry
) -> bool:
    """Start the virtual rooms."""
    direct = entry.data.get(CONF_MODE) == MODE_DIRECT
    bridge = DirectBridge(hass, entry) if direct else Bridge(hass, entry)
    try:
        await bridge.async_start()
    except OSError as err:
        await bridge.async_stop()
        raise ConfigEntryNotReady(
            f"Could not open the ports for the rooms: {err}"
        ) from err
    entry.runtime_data = bridge
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: CalderaBridgeConfigEntry
) -> bool:
    """Stop the virtual rooms."""
    await entry.runtime_data.async_stop()
    return True


async def _async_options_updated(
    hass: HomeAssistant, entry: CalderaBridgeConfigEntry
) -> None:
    """Restart with the new set of rooms."""
    await hass.config_entries.async_reload(entry.entry_id)
