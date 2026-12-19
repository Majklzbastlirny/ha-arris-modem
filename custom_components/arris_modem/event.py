from __future__ import annotations

from homeassistant.components.event import EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import ArrisCoordinator, build_device_info, classify_event, clean_event_desc

# classify_event() buckets, plus a catch-all for everything else in the log,
# plus reboot detection derived from an uptime drop
EVENT_TYPE_OTHER = "other"
EVENT_TYPE_REBOOT = "ModemReboot"
EVENT_TYPES = ["T3", "T4", "ToD_NoResponse", "RangingRetriesExhausted", EVENT_TYPE_OTHER, EVENT_TYPE_REBOOT]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: ArrisCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities([ArrisDocsisEventEntity(entry, coordinator)])


class ArrisDocsisEventEntity(CoordinatorEntity[ArrisCoordinator], EventEntity):
    """Fires once per new modem log entry, so each one shows in the Logbook."""

    _attr_has_entity_name = True
    _attr_event_types = EVENT_TYPES

    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"arris_docsis_event_{entry.entry_id}"
        self._attr_name = "DOCSIS event"

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self._entry, self.coordinator)

    @callback
    def _handle_coordinator_update(self) -> None:
        # A refresh that fails after a success still notifies listeners once,
        # with the previous poll's data in coordinator.data. Only process
        # events on successful refreshes or every outage would re-fire the
        # last poll's events (duplicate Logbook entries).
        if self.coordinator.last_update_success:
            if self.coordinator.data.modem_rebooted:
                self._trigger_event(
                    EVENT_TYPE_REBOOT,
                    {
                        "message": "Modem uptime dropped - reboot detected",
                        "uptime_seconds": self.coordinator.data.uptime_seconds,
                    },
                )
                self.async_write_ha_state()
            for ev in self.coordinator.data.new_events or []:
                desc = ev.get("Description", "")
                self._trigger_event(
                    classify_event(desc) or EVENT_TYPE_OTHER,
                    {
                        "message": clean_event_desc(desc),
                        "description_raw": desc,
                        "event_id": ev.get("Event ID"),
                        "event_level": ev.get("Event Level"),
                        "modem_time": ev.get("Date Time"),
                    },
                )
                # write per trigger so multiple events in one poll each get recorded
                self.async_write_ha_state()
        super()._handle_coordinator_update()
