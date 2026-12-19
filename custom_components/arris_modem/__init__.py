from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry

from .const import (
    DOMAIN,
    CONF_HOST,
    CONF_SCAN_INTERVAL,
    CONF_TIMEOUT,
    CONF_ENABLE_RATES,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_TIMEOUT,
    DEFAULT_ENABLE_RATES,
)
from .coordinator import ArrisCoordinator

PLATFORMS = ["sensor", "binary_sensor", "event"]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    hass.data.setdefault(DOMAIN, {})
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault(entry.entry_id, {})
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    host = entry.data[CONF_HOST]
    scan_interval = entry.options.get(CONF_SCAN_INTERVAL, entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
    timeout = entry.options.get(CONF_TIMEOUT, entry.data.get(CONF_TIMEOUT, DEFAULT_TIMEOUT))
    enable_rates = entry.options.get(CONF_ENABLE_RATES, entry.data.get(CONF_ENABLE_RATES, DEFAULT_ENABLE_RATES))

    coordinator = ArrisCoordinator(
        hass,
        config_entry=entry,
        host=host,
        scan_interval_s=int(scan_interval),
        timeout_s=float(timeout),
        enable_rates=bool(enable_rates),
    )
    await coordinator.async_config_entry_first_refresh()

    hass.data[DOMAIN][entry.entry_id]["coordinator"] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        manager = hass.data[DOMAIN].get(entry.entry_id, {}).get("manager")
        if manager is not None:
            manager.async_detach()
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return ok
