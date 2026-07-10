from __future__ import annotations

import re
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN

_MAC_RE = re.compile(r"\b(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\b")
_REDACT_KEYS = {"serial", "serial_number"}


def _scrub(obj: Any) -> Any:
    """Recursively mask MAC addresses and serial numbers."""
    if isinstance(obj, dict):
        return {
            k: "**REDACTED**" if str(k).lower() in _REDACT_KEYS else _scrub(v)
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [_scrub(v) for v in obj]
    if isinstance(obj, str):
        return _MAC_RE.sub("**:**:**:**:**:**", obj)
    return obj


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    data = coordinator.data

    return {
        "entry": {
            "data": dict(entry.data),
            "options": dict(entry.options),
        },
        "last_update_success": coordinator.last_update_success,
        "data": _scrub(
            {
                "summary": data.summary,
                "versions": data.versions,
                "downstream": data.downstream,
                "upstream": data.upstream,
                "events": data.events,
                "ds_rates": data.ds_rates,
                "new_events_count": data.new_events_count,
                "rolling_events_15m": data.rolling_events_15m,
                "ds_channel_count": data.ds_channel_count,
                "us_channel_count": data.us_channel_count,
                "channel_map_changed": data.channel_map_changed,
                "uptime_seconds": data.uptime_seconds,
                "modem_rebooted": data.modem_rebooted,
                "fetch_ms_status": data.fetch_ms_status,
                "fetch_ms_event": data.fetch_ms_event,
                "parse_ms": data.parse_ms,
            }
        ),
    }
