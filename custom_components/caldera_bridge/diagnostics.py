"""Diagnostics for Caldera Bridge."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import CalderaBridgeConfigEntry

# Addresses on the network; Plex tokens are already redacted by the library.
TO_REDACT = {"ip", "address", "addresses", "allowed", "head", "response", "src"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: CalderaBridgeConfigEntry
) -> dict[str, Any]:
    """Return the configuration and the live state of the rooms."""
    return async_redact_data(
        {
            "entry": {"data": dict(entry.data), "options": dict(entry.options)},
            "bridge": entry.runtime_data.diagnostics(),
        },
        TO_REDACT,
    )
