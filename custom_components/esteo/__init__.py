"""Support for Esteo (Chery RU) vehicles."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.typing import ConfigType

from .const import CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_SEC, DOMAIN
from .coordinator import EsteoCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.CLIMATE, Platform.DEVICE_TRACKER, Platform.LOCK, Platform.SENSOR, Platform.SWITCH]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Esteo component."""
    hass.data.setdefault(DOMAIN, {})
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up an Esteo vehicle from a config entry."""
    scan_interval = entry.options.get(
        CONF_SCAN_INTERVAL,
        entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_SEC),
    )

    coordinator = EsteoCoordinator(
        hass,
        dict(entry.data),
        int(scan_interval),
        config_entry=entry,
    )
    coordinator.set_entry_update_callback(
        lambda: _persist_tokens(hass, entry, coordinator)
    )
    await coordinator.async_config_entry_first_refresh()
    # Re-persist in case tokens were rotated during the first refresh
    _persist_tokens(hass, entry, coordinator)

    hass.data[DOMAIN][entry.entry_id] = coordinator
    # Near-real-time push updates (graceful fallback to polling if unavailable)
    coordinator.start_mqtt()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    return True


def _persist_tokens(hass: HomeAssistant, entry: ConfigEntry, coordinator) -> None:
    """Persist coordinator-side credential updates into entry.data.

    Only writes when something actually changed, to avoid reload storms
    (async_reload_entry listens for entry updates). Works even when
    entry.data is immutable (HA >= 2025.x): we build a new dict from the
    CURRENT entry.data plus the fresh credentials.
    """
    tokens = coordinator._token_snapshot()
    user_token = coordinator._entry_data.get("user_token")
    account_id = coordinator.account_id
    new_data = dict(entry.data)
    changed = False

    def _set(key: str, value) -> None:
        nonlocal changed
        if value is not None and new_data.get(key) != value:
            new_data[key] = value
            changed = True

    _set("access_token", tokens.get("access_token"))
    _set("refresh_token", tokens.get("refresh_token"))
    _set("expires_at", tokens.get("expires_at"))
    _set("user_token", user_token)
    _set("account_id", account_id)
    if changed:
        hass.config_entries.async_update_entry(entry, data=new_data)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload an Esteo config entry."""
    coordinator: EsteoCoordinator | None = hass.data[DOMAIN].get(entry.entry_id)
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        if coordinator is not None:
            await coordinator.async_unload()
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the config entry when its options change."""
    await hass.config_entries.async_reload(entry.entry_id)