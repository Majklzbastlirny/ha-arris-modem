from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Set, List
import re

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.components.sensor import SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import (
    ArrisCoordinator,
    ArrisData,
    build_device_info,
    classify_event,
    clean_event_desc,
)


# ----------------------------
# Helpers
# ----------------------------

def _slug(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "_", s)
    return s.strip("_")


def _to_float(s: str) -> Optional[float]:
    if not s:
        return None
    m = re.match(r"^([+-]?\d+(?:\.\d+)?)", s.strip())
    if not m:
        return None
    try:
        return float(m.group(1))
    except Exception:
        return None


def _to_int(s: str) -> Optional[int]:
    if not s:
        return None
    m = re.match(r"^([+-]?\d+)", s.strip())
    if not m:
        return None
    try:
        return int(m.group(1))
    except Exception:
        return None


def _channel_label(row: Dict[str, str]) -> str:
    return row.get("", "") or row.get(" ", "") or ""


def _find_row_by_label(rows: List[Dict[str, str]], label: str) -> Optional[Dict[str, str]]:
    for r in rows:
        if _channel_label(r) == label:
            return r
    return None


def _is_valid_ds_row(row: Dict[str, str]) -> bool:
    lbl = _channel_label(row)
    return (
        bool(lbl and lbl.lower().startswith("downstream"))
        and _to_float(row.get("DCID", "")) is not None
        and "mhz" in (row.get("Freq", "") or "").lower()
        and _to_float(row.get("Power", "")) is not None
        and _to_float(row.get("SNR", "")) is not None
    )


def _is_valid_us_row(row: Dict[str, str]) -> bool:
    lbl = _channel_label(row)
    return (
        bool(lbl and lbl.lower().startswith("upstream"))
        and _to_float(row.get("UCID", "")) is not None
        and "mhz" in (row.get("Freq", "") or "").lower()
        and _to_float(row.get("Power", "")) is not None
    )


def _bits_per_symbol(mod: str) -> Optional[int]:
    """Best-effort mapping from modulation label to bits/symbol."""
    if not mod:
        return None
    m = mod.strip().upper()
    if "QPSK" in m:
        return 2
    # e.g. 16QAM, 64QAM, 256QAM
    mm = re.search(r"(\d+)\s*QAM", m)
    if mm:
        try:
            val = int(mm.group(1))
            # log2(val) only if power-of-two; but typical DOCSIS QAM are.
            return val.bit_length() - 1 if (val & (val - 1) == 0) else None
        except Exception:
            return None
    return None


def _parse_symbol_rate_msym_s(s: str) -> Optional[float]:
    """
    Parse 'Symbol Rate' like:
      - '2560 kSym/s' -> 2.560 Msym/s
      - '5.12 Msym/s' -> 5.12 Msym/s
    Returns Msym/s.
    """
    if not s:
        return None
    txt = s.strip()
    v = _to_float(txt)
    if v is None:
        return None
    u = txt.lower()
    if "ksym" in u:
        return v / 1000.0
    if "msym" in u:
        return v
    # fallback: assume kSym/s (common in Arris UI)
    return v / 1000.0


DS_INT_COLS = {"Correcteds", "Uncorrectables", "Octets"}
MEAS_FLOAT_COLS = {"Power", "SNR", "Freq"}


# ----------------------------
# Setup (coordinator už vzniká v __init__.py)
# ----------------------------

async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: ArrisCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    manager = ArrisEntityManager(hass, entry, coordinator, async_add_entities)
    await manager.async_init_entities()
    manager.async_attach()
    entry.async_on_unload(manager.async_detach)

    hass.data[DOMAIN][entry.entry_id]["manager"] = manager


# ----------------------------
# Entity Manager
# ----------------------------

class ArrisEntityManager:
    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: ArrisCoordinator,
        add_entities: AddEntitiesCallback,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self._add_entities = add_entities
        self._known_unique_ids: Set[str] = set()
        self._unsub = None

    async def async_init_entities(self) -> None:
        fixed: List[SensorEntity] = [
            ArrisSummarySensor(self.entry, self.coordinator, "CM Status", "arris_cm_status", diagnostic=True),
            ArrisUptimeSensor(self.entry, self.coordinator),
            ArrisLastBootSensor(self.entry, self.coordinator),
            ArrisFirmwareVersionSensor(self.entry, self.coordinator),

            # event counters (diagnostic)
            ArrisEventNewCountSensor(self.entry, self.coordinator),
            ArrisLastEventSensor(self.entry, self.coordinator),
            ArrisEventNewTypeSensor(self.entry, self.coordinator, "T3"),
            ArrisEventNewTypeSensor(self.entry, self.coordinator, "T4"),
            ArrisEventNewTypeSensor(self.entry, self.coordinator, "ToD_NoResponse"),
            ArrisEventNewTypeSensor(self.entry, self.coordinator, "RangingRetriesExhausted"),

            ArrisEventRolling15mSensor(self.entry, self.coordinator, "T3"),
            ArrisEventRolling15mSensor(self.entry, self.coordinator, "T4"),
            ArrisEventRolling15mSensor(self.entry, self.coordinator, "ToD_NoResponse"),
            ArrisEventRolling15mSensor(self.entry, self.coordinator, "RangingRetriesExhausted"),

            ArrisEventsNewTotalSensor(self.entry, self.coordinator),
            ArrisEventTotalByTypeSensor(self.entry, self.coordinator, "T3"),
            ArrisEventTotalByTypeSensor(self.entry, self.coordinator, "T4"),
            ArrisEventTotalByTypeSensor(self.entry, self.coordinator, "ToD_NoResponse"),
            ArrisEventTotalByTypeSensor(self.entry, self.coordinator, "RangingRetriesExhausted"),

            # channel map + counts (diagnostic)
            ArrisChannelCountSensor(self.entry, self.coordinator, "downstream"),
            ArrisChannelCountSensor(self.entry, self.coordinator, "upstream"),

            # timing diagnostics
            ArrisTimingSensor(self.entry, self.coordinator, "fetch_ms_status", "Fetch status", "ms"),
            ArrisTimingSensor(self.entry, self.coordinator, "fetch_ms_event", "Fetch event", "ms"),
            ArrisTimingSensor(self.entry, self.coordinator, "parse_ms", "Parse time", "ms"),

            # super sensors (primary)
            ArrisDSSNRMinSensor(self.entry, self.coordinator),
            ArrisDSSNRAvgSensor(self.entry, self.coordinator),
            ArrisDSPowerMinSensor(self.entry, self.coordinator),
            ArrisDSPowerMaxSensor(self.entry, self.coordinator),
            ArrisUSPowerMaxSensor(self.entry, self.coordinator),
            ArrisUSPowerAvgSensor(self.entry, self.coordinator),

            ArrisDSUncorrectablesRateSumSensor(self.entry, self.coordinator),
            ArrisDSCorrectedsRateSumSensor(self.entry, self.coordinator),
            ArrisDSOctetsRateSumSensor(self.entry, self.coordinator),

            # capacity total (diagnostic)
            ArrisUSCapacityTotalSensor(self.entry, self.coordinator),
        ]
        self._register_and_add(fixed)
        self._register_and_add(self._build_channel_entities(self.coordinator.data))

    @callback
    def async_attach(self) -> None:
        if self._unsub is None:
            self._unsub = self.coordinator.async_add_listener(self._handle_update)

    @callback
    def async_detach(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    @callback
    def _handle_update(self) -> None:
        self._register_and_add(self._build_channel_entities(self.coordinator.data))

    def _register_and_add(self, entities: List[SensorEntity]) -> None:
        new_ents: List[SensorEntity] = []
        for e in entities:
            uid = e.unique_id
            if not uid or uid in self._known_unique_ids:
                continue
            self._known_unique_ids.add(uid)
            new_ents.append(e)
        if new_ents:
            self._add_entities(new_ents, update_before_add=False)

    def _build_channel_entities(self, data: ArrisData) -> List[SensorEntity]:
        ents: List[SensorEntity] = []

        ds_metrics = [
            ("Power", "power_dbmv"),
            ("SNR", "snr_db"),
            ("Correcteds", "correcteds"),
            ("Uncorrectables", "uncorrectables"),
            ("Octets", "octets"),
            ("Freq", "freq"),
        ]
        for row in data.downstream:
            if not _is_valid_ds_row(row):
                continue
            lbl = _channel_label(row)
            for col, suffix in ds_metrics:
                ents.append(ArrisChannelMetricSensor(self.entry, self.coordinator, "downstream", lbl, col, suffix))
            # rates -> Diagnostics, precision 3
            for rate_col in ("Correcteds_per_s", "Uncorrectables_per_s", "Octets_per_s"):
                ents.append(ArrisChannelRateSensor(self.entry, self.coordinator, "downstream", lbl, rate_col))

        us_metrics = [
            ("Power", "power_dbmv"),
            ("Freq", "freq"),
        ]
        for row in data.upstream:
            if not _is_valid_us_row(row):
                continue
            lbl = _channel_label(row)
            for col, suffix in us_metrics:
                ents.append(ArrisChannelMetricSensor(self.entry, self.coordinator, "upstream", lbl, col, suffix))

            # capacity estimate per upstream channel (Diagnostic)
            ents.append(ArrisUSCapacitySensor(self.entry, self.coordinator, lbl))

        return ents


# ----------------------------
# Base
# ----------------------------

class ArrisBase(CoordinatorEntity[ArrisCoordinator], SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(coordinator)
        self._entry = entry

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self._entry, self.coordinator)

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success


# ----------------------------
# Summary / Uptime (Diagnostics)
# ----------------------------

class ArrisSummarySensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator, key: str, unique_id: str, diagnostic: bool = False) -> None:
        super().__init__(entry, coordinator)
        self._key = key
        self._attr_unique_id = f"{unique_id}_{entry.entry_id}"
        self._attr_name = key
        if diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        return (self.coordinator.data.summary or {}).get(self._key)


class ArrisUptimeSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_uptime_seconds_{entry.entry_id}"
        self._attr_name = "Uptime"
        self._attr_native_unit_of_measurement = "s"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 0
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        return self.coordinator.data.uptime_seconds

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        txt = (self.coordinator.data.summary or {}).get("System Uptime")
        return {"uptime_text": txt}


class ArrisLastBootSensor(ArrisBase):
    """Boot moment derived from uptime; only moves when it shifts >5 min
    (uptime has 1-minute resolution, so the naive value jitters every poll)."""

    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_last_boot_{entry.entry_id}"
        self._attr_name = "Last boot"
        self._attr_device_class = SensorDeviceClass.TIMESTAMP
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._boot: Optional[datetime] = None

    @property
    def native_value(self):
        up = self.coordinator.data.uptime_seconds
        if up is None:
            return self._boot
        candidate = dt_util.utcnow() - timedelta(seconds=up)
        if self._boot is None or abs((candidate - self._boot).total_seconds()) > 300:
            self._boot = candidate
        return self._boot


class ArrisFirmwareVersionSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_firmware_version_{entry.entry_id}"
        self._attr_name = "Firmware version"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        return (self.coordinator.data.versions or {}).get("sw_rev")

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        v = self.coordinator.data.versions or {}
        return {
            "model": v.get("model"),
            "hardware_revision": v.get("hw_rev"),
            "bootloader": v.get("bootr"),
            "serial_number": v.get("serial"),
            "system": v.get("system"),
        }


# ----------------------------
# Events (Diagnostics)
# ----------------------------

class ArrisEventNewCountSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_event_new_count_{entry.entry_id}"
        self._attr_name = "Event new count"
        self._attr_native_unit_of_measurement = "events"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 0
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        return int(self.coordinator.data.new_events_count or 0)

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        le = self.coordinator.data.last_event or {}
        return {
            "last_event_dt": le.get("Date Time"),
            "last_event_id": le.get("Event ID"),
            "last_event_level": le.get("Event Level"),
            "last_event_desc": le.get("Description"),
        }


class ArrisLastEventSensor(ArrisBase):
    """State = human-readable text of the newest event log entry."""

    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_last_event_{entry.entry_id}"
        self._attr_name = "Last event"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        le = self.coordinator.data.last_event
        if not le:
            return None
        # HA rejects states longer than 255 chars
        return clean_event_desc(le.get("Description", ""))[:255] or None

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        le = self.coordinator.data.last_event or {}
        return {
            "description_raw": le.get("Description"),
            "event_id": le.get("Event ID"),
            "event_level": le.get("Event Level"),
            "modem_time": le.get("Date Time"),
            "classified_as": classify_event(le.get("Description", "")),
        }


class ArrisEventNewTypeSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator, event_type: str) -> None:
        super().__init__(entry, coordinator)
        self._t = event_type
        self._attr_unique_id = f"arris_event_new_{_slug(event_type)}_{entry.entry_id}"
        self._attr_name = f"Event new {event_type}"
        self._attr_native_unit_of_measurement = "events"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 0
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        return int((self.coordinator.data.new_events_breakdown or {}).get(self._t, 0))


class ArrisEventRolling15mSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator, event_type: str) -> None:
        super().__init__(entry, coordinator)
        self._t = event_type
        self._attr_unique_id = f"arris_event_{_slug(event_type)}_15m_{entry.entry_id}"
        self._attr_name = f"{event_type} last 15 min"
        self._attr_native_unit_of_measurement = "events"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 0
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        return int((self.coordinator.data.rolling_events_15m or {}).get(self._t, 0))


class ArrisEventsNewTotalSensor(ArrisBase, RestoreEntity):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_events_new_total_{entry.entry_id}"
        self._attr_name = "Events new total"
        self._attr_native_unit_of_measurement = "events"
        self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        self._attr_suggested_display_precision = 0
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._total: int = 0

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last and last.state not in (None, "", "unknown", "unavailable"):
            try:
                self._total = int(float(last.state))
            except Exception:
                self._total = 0

    @callback
    def _handle_coordinator_update(self) -> None:
        # Coordinator reports 0 for the priming poll, so every increment is real.
        inc = int(self.coordinator.data.new_events_count or 0)
        if inc > 0:
            self._total += inc
        self.async_write_ha_state()

    @property
    def native_value(self):
        return self._total


class ArrisEventTotalByTypeSensor(ArrisBase, RestoreEntity):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator, event_type: str) -> None:
        super().__init__(entry, coordinator)
        self._t = event_type
        self._attr_unique_id = f"arris_event_total_{_slug(event_type)}_{entry.entry_id}"
        self._attr_name = f"Total {event_type}"
        self._attr_native_unit_of_measurement = "events"
        self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        self._attr_suggested_display_precision = 0
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._total: int = 0

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last and last.state not in (None, "", "unknown", "unavailable"):
            try:
                self._total = int(float(last.state))
            except Exception:
                self._total = 0

    @callback
    def _handle_coordinator_update(self) -> None:
        inc = int((self.coordinator.data.new_events_breakdown or {}).get(self._t, 0))
        if inc > 0:
            self._total += inc
        self.async_write_ha_state()

    @property
    def native_value(self):
        return self._total


# ----------------------------
# Channel counts + timing (Diagnostics)
# ----------------------------

class ArrisChannelCountSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator, direction: str) -> None:
        super().__init__(entry, coordinator)
        self._dir = direction
        self._attr_unique_id = f"arris_{direction}_channel_count_{entry.entry_id}"
        self._attr_name = f"{'DS' if direction=='downstream' else 'US'} Channel count"
        self._attr_native_unit_of_measurement = "ch"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 0
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        d = self.coordinator.data
        return int(d.ds_channel_count if self._dir == "downstream" else d.us_channel_count)


class ArrisTimingSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator, field: str, name: str, unit: str) -> None:
        super().__init__(entry, coordinator)
        self._field = field
        self._attr_unique_id = f"arris_timing_{_slug(field)}_{entry.entry_id}"
        self._attr_name = name
        self._attr_native_unit_of_measurement = unit
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 1
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        v = getattr(self.coordinator.data, self._field, None)
        return None if v is None else float(v)


# ----------------------------
# Channel sensors
# ----------------------------

class ArrisChannelMetricSensor(ArrisBase):
    def __init__(
        self,
        entry: ConfigEntry,
        coordinator: ArrisCoordinator,
        direction: str,
        channel_label: str,
        source_col: str,
        entity_suffix: str,
    ) -> None:
        super().__init__(entry, coordinator)
        self._direction = direction
        self._channel_label = channel_label
        self._source_col = source_col
        self._entity_suffix = entity_suffix

        self._attr_unique_id = f"arris_{direction}_{_slug(channel_label)}_{_slug(entity_suffix)}_{entry.entry_id}"
        dir_short = "DS" if direction == "downstream" else "US"
        self._attr_name = f"{dir_short} {channel_label} {source_col}"

        if source_col in MEAS_FLOAT_COLS:
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_suggested_display_precision = 2 if source_col in ("Power", "SNR") else 3
        elif direction == "downstream" and source_col in DS_INT_COLS:
            self._attr_state_class = SensorStateClass.TOTAL_INCREASING
            self._attr_suggested_display_precision = 0

        if source_col == "Power":
            self._attr_native_unit_of_measurement = "dBmV"
        elif source_col == "SNR":
            self._attr_native_unit_of_measurement = "dB"
        elif source_col == "Freq":
            self._attr_native_unit_of_measurement = "MHz"

    def _find_row(self) -> Optional[Dict[str, str]]:
        rows = self.coordinator.data.downstream if self._direction == "downstream" else self.coordinator.data.upstream
        return _find_row_by_label(rows, self._channel_label)

    @property
    def native_value(self):
        r = self._find_row()
        if not r:
            return None
        raw = r.get(self._source_col, "")

        if self._direction == "downstream" and self._source_col in DS_INT_COLS:
            return _to_int(raw)
        if self._source_col in MEAS_FLOAT_COLS:
            return _to_float(raw)

        v = _to_float(raw)
        return v if v is not None else raw

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        r = self._find_row() or {}
        attrs: Dict[str, Any] = {}
        for k in ("DCID", "UCID", "Freq", "Modulation", "Channel Type", "Symbol Rate"):
            if r.get(k):
                attrs[k] = r.get(k)
        return attrs


class ArrisChannelRateSensor(ArrisBase):
    """Per-second derived metrics -> Diagnostics."""
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator, direction: str, channel_label: str, rate_col: str) -> None:
        super().__init__(entry, coordinator)
        self._direction = direction
        self._channel_label = channel_label
        self._rate_col = rate_col

        self._attr_unique_id = f"arris_{direction}_{_slug(channel_label)}_{_slug(rate_col)}_{entry.entry_id}"
        dir_short = "DS" if direction == "downstream" else "US"
        self._attr_name = f"{dir_short} {channel_label} {rate_col}"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 3
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

        if rate_col.lower().startswith("octets"):
            self._attr_native_unit_of_measurement = "B/s"
        else:
            self._attr_native_unit_of_measurement = "1/s"

    @property
    def native_value(self):
        data: ArrisData = self.coordinator.data
        rates = data.ds_rates if self._direction == "downstream" else data.us_rates
        v = (rates.get(self._channel_label, {}) or {}).get(self._rate_col)
        return None if v is None else float(v)

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        rows = self.coordinator.data.downstream if self._direction == "downstream" else self.coordinator.data.upstream
        r = _find_row_by_label(rows, self._channel_label)
        if not r:
            return {}
        return {
            "Freq": r.get("Freq"),
            "Modulation": r.get("Modulation"),
            "Channel Type": r.get("Channel Type"),
        }


# ----------------------------
# Upstream capacity estimate (Diagnostics)
# ----------------------------

class ArrisUSCapacitySensor(ArrisBase):
    """
    Per upstream channel estimate:
      capacity_Mbit_s ≈ (SymbolRate_Msym_s) * bits_per_symbol(modulation)
    """
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator, channel_label: str) -> None:
        super().__init__(entry, coordinator)
        self._channel_label = channel_label
        self._attr_unique_id = f"arris_upstream_{_slug(channel_label)}_capacity_mbit_s_{entry.entry_id}"
        self._attr_name = f"US {channel_label} capacity estimate"
        self._attr_native_unit_of_measurement = "Mbit/s"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 2
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        r = _find_row_by_label(self.coordinator.data.upstream or [], self._channel_label)
        if not r:
            return None

        sym = _parse_symbol_rate_msym_s(r.get("Symbol Rate", ""))
        bps = _bits_per_symbol(r.get("Modulation", "") or r.get("Channel Type", ""))

        if sym is None or bps is None:
            return None
        return float(sym) * float(bps)

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        r = _find_row_by_label(self.coordinator.data.upstream or [], self._channel_label) or {}
        return {
            "Symbol Rate": r.get("Symbol Rate"),
            "Modulation": r.get("Modulation"),
            "Channel Type": r.get("Channel Type"),
        }


class ArrisUSCapacityTotalSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_upstream_capacity_total_mbit_s_{entry.entry_id}"
        self._attr_name = "US capacity estimate total"
        self._attr_native_unit_of_measurement = "Mbit/s"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 2
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        """
        Sum of per-channel capacity estimates, deduped by channel label.
        Also ignores invalid/ghost rows.
        """
        total = 0.0
        any_val = False
        seen: Set[str] = set()

        for r in self.coordinator.data.upstream or []:
            lbl = _channel_label(r)
            if not lbl:
                continue
            if lbl in seen:
                continue

            # Validate upstream row (avoid parser artefacts)
            ucid = _to_float(r.get("UCID", ""))
            freq = (r.get("Freq", "") or "").lower()
            pwr = _to_float(r.get("Power", ""))
            if ucid is None or ("mhz" not in freq) or (pwr is None):
                continue

            sym = _parse_symbol_rate_msym_s(r.get("Symbol Rate", ""))
            bps = _bits_per_symbol(r.get("Modulation", "") or r.get("Channel Type", ""))

            if sym is None or bps is None:
                continue

            seen.add(lbl)
            any_val = True
            total += float(sym) * float(bps)

        return total if any_val else None

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """
        Helpful debug: shows which channels were included.
        """
        included = []
        for r in self.coordinator.data.upstream or []:
            lbl = _channel_label(r)
            if not lbl:
                continue
            sym = _parse_symbol_rate_msym_s(r.get("Symbol Rate", ""))
            bps = _bits_per_symbol(r.get("Modulation", "") or r.get("Channel Type", ""))
            if sym is None or bps is None:
                continue
            included.append(lbl)
        return {"included_channels": sorted(set(included))}


# ----------------------------
# Super sensors (primary)
# ----------------------------

class ArrisDSSNRMinSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_ds_snr_min_{entry.entry_id}"
        self._attr_name = "DS SNR min"
        self._attr_native_unit_of_measurement = "dB"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 2

    @property
    def native_value(self):
        min_snr = None
        for r in self.coordinator.data.downstream or []:
            snr = _to_float(r.get("SNR", ""))
            if snr is None:
                continue
            if min_snr is None or snr < min_snr:
                min_snr = snr
        return min_snr


class ArrisDSSNRAvgSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_ds_snr_avg_{entry.entry_id}"
        self._attr_name = "DS SNR avg"
        self._attr_native_unit_of_measurement = "dB"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 2

    @property
    def native_value(self):
        vals = []
        for r in self.coordinator.data.downstream or []:
            v = _to_float(r.get("SNR", ""))
            if v is not None:
                vals.append(v)
        return None if not vals else sum(vals) / len(vals)


class ArrisDSPowerMinSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_ds_power_min_{entry.entry_id}"
        self._attr_name = "DS Power min"
        self._attr_native_unit_of_measurement = "dBmV"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 2

    @property
    def native_value(self):
        m = None
        for r in self.coordinator.data.downstream or []:
            v = _to_float(r.get("Power", ""))
            if v is None:
                continue
            if m is None or v < m:
                m = v
        return m


class ArrisDSPowerMaxSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_ds_power_max_{entry.entry_id}"
        self._attr_name = "DS Power max"
        self._attr_native_unit_of_measurement = "dBmV"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 2

    @property
    def native_value(self):
        m = None
        for r in self.coordinator.data.downstream or []:
            v = _to_float(r.get("Power", ""))
            if v is None:
                continue
            if m is None or v > m:
                m = v
        return m


class ArrisUSPowerMaxSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_us_power_max_{entry.entry_id}"
        self._attr_name = "US Power max"
        self._attr_native_unit_of_measurement = "dBmV"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 2

    @property
    def native_value(self):
        m = None
        for r in self.coordinator.data.upstream or []:
            v = _to_float(r.get("Power", ""))
            if v is None:
                continue
            if m is None or v > m:
                m = v
        return m


class ArrisUSPowerAvgSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_us_power_avg_{entry.entry_id}"
        self._attr_name = "US Power avg"
        self._attr_native_unit_of_measurement = "dBmV"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 2

    @property
    def native_value(self):
        vals = []
        for r in self.coordinator.data.upstream or []:
            v = _to_float(r.get("Power", ""))
            if v is not None:
                vals.append(v)
        return None if not vals else sum(vals) / len(vals)


class ArrisDSUncorrectablesRateSumSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_ds_uncorrectables_per_s_sum_{entry.entry_id}"
        self._attr_name = "DS Uncorrectables rate sum"
        self._attr_native_unit_of_measurement = "1/s"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 3

    @property
    def native_value(self):
        rates = self.coordinator.data.ds_rates
        if not rates:
            return None
        total = 0.0
        for _, m in rates.items():
            v = m.get("Uncorrectables_per_s")
            if v is not None:
                total += float(v)
        return total


class ArrisDSCorrectedsRateSumSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_ds_correcteds_per_s_sum_{entry.entry_id}"
        self._attr_name = "DS Correcteds rate sum"
        self._attr_native_unit_of_measurement = "1/s"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 3

    @property
    def native_value(self):
        rates = self.coordinator.data.ds_rates
        if not rates:
            return None
        total = 0.0
        for _, m in rates.items():
            v = m.get("Correcteds_per_s")
            if v is not None:
                total += float(v)
        return total


class ArrisDSOctetsRateSumSensor(ArrisBase):
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_ds_octets_per_s_sum_{entry.entry_id}"
        self._attr_name = "DS Octets rate sum"
        self._attr_native_unit_of_measurement = "B/s"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_suggested_display_precision = 3

    @property
    def native_value(self):
        rates = self.coordinator.data.ds_rates
        if not rates:
            return None
        total = 0.0
        for _, m in rates.items():
            v = m.get("Octets_per_s")
            if v is not None:
                total += float(v)
        return total
