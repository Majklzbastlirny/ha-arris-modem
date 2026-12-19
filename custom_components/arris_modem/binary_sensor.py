from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DOMAIN,
    CONF_THR_DS_SNR_DEGRADED,
    CONF_THR_DS_SNR_CRITICAL,
    CONF_THR_US_PWR_DEGRADED,
    CONF_THR_US_PWR_CRITICAL,
    CONF_THR_UNCORR_DEGRADED,
    CONF_THR_UNCORR_CRITICAL,
    THRESH_DS_SNR_DEGRADED,
    THRESH_DS_SNR_CRITICAL,
    THRESH_US_PWR_DEGRADED,
    THRESH_US_PWR_CRITICAL,
    THRESH_DS_UNCORR_RATE_DEGRADED,
    THRESH_DS_UNCORR_RATE_CRITICAL,
    WINDOW_DEGRADED_MINUTES,
    WINDOW_RANGING_MINUTES,
)
from .coordinator import ArrisCoordinator, _parse_float_prefix, build_device_info


def _ds_snr_min(coordinator: ArrisCoordinator) -> Optional[float]:
    m = None
    for r in coordinator.data.downstream or []:
        snr = _parse_float_prefix(r.get("SNR", ""))
        if snr is None:
            continue
        if m is None or snr < m:
            m = snr
    return m


def _us_pwr_max(coordinator: ArrisCoordinator) -> Optional[float]:
    m = None
    for r in coordinator.data.upstream or []:
        p = _parse_float_prefix(r.get("Power", ""))
        if p is None:
            continue
        if m is None or p > m:
            m = p
    return m


def _ds_uncorr_rate_sum(coordinator: ArrisCoordinator) -> float:
    total = 0.0
    for _, d in (coordinator.data.ds_rates or {}).items():
        v = d.get("Uncorrectables_per_s")
        if v is not None:
            total += float(v)
    return total


@dataclass(frozen=True)
class Thresholds:
    snr_degraded: float = THRESH_DS_SNR_DEGRADED
    snr_critical: float = THRESH_DS_SNR_CRITICAL
    us_pwr_degraded: float = THRESH_US_PWR_DEGRADED
    us_pwr_critical: float = THRESH_US_PWR_CRITICAL
    uncorr_degraded: float = THRESH_DS_UNCORR_RATE_DEGRADED
    uncorr_critical: float = THRESH_DS_UNCORR_RATE_CRITICAL


class ArrisBinaryBase(CoordinatorEntity[ArrisCoordinator], BinarySensorEntity):
    _attr_has_entity_name = True

    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(coordinator)
        self._entry = entry

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self._entry, self.coordinator)


class ArrisRangingIssuesBinary(ArrisBinaryBase):
    """Diagnostics: True if (last 15 min) T4 >= 1 or T3 >= 3"""
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_ranging_issues_{entry.entry_id}"
        self._attr_name = "Ranging issues"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def is_on(self) -> bool:
        r15 = self.coordinator.data.rolling_events_15m or {}
        t3 = int(r15.get("T3", 0))
        t4 = int(r15.get("T4", 0))
        return (t4 >= 1) or (t3 >= 3)

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        r15 = self.coordinator.data.rolling_events_15m or {}
        return {
            "window_minutes": WINDOW_RANGING_MINUTES,
            "t3_15m": int(r15.get("T3", 0)),
            "t4_15m": int(r15.get("T4", 0)),
        }


class ArrisChannelMapChangedBinary(ArrisBinaryBase):
    """Diagnostics: True for the refresh when map changed."""
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"arris_channel_map_changed_{entry.entry_id}"
        self._attr_name = "Channel map changed"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def is_on(self) -> bool:
        return bool(getattr(self.coordinator.data, "channel_map_changed", False))

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        return {
            "ds_channel_count": int(getattr(self.coordinator.data, "ds_channel_count", 0)),
            "us_channel_count": int(getattr(self.coordinator.data, "us_channel_count", 0)),
        }


class ArrisLinkDegradedBinary(ArrisBinaryBase):
    """
    Primary: sustained degraded for ~WINDOW_DEGRADED_MINUTES.
    Condition if any of:
      - ds_snr_min < 33 dB
      - us_pwr_max > 51 dBmV
      - ds_uncorr_rate_sum > 1.0 1/s
      - ranging issues (T4>=1 or T3>=3 in last 15 min)
    """
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator, thr: Thresholds) -> None:
        super().__init__(entry, coordinator)
        self._thr = thr
        self._attr_unique_id = f"arris_link_degraded_{entry.entry_id}"
        self._attr_name = "Link degraded"

        self._streak: int = 0
        self._required = max(
            1,
            int(WINDOW_DEGRADED_MINUTES * 60 / max(5, coordinator.update_interval.total_seconds())),
        )

    def _condition(self) -> Dict[str, Any]:
        snr = _ds_snr_min(self.coordinator)
        us = _us_pwr_max(self.coordinator)
        unc = _ds_uncorr_rate_sum(self.coordinator)
        r15 = self.coordinator.data.rolling_events_15m or {}
        t3 = int(r15.get("T3", 0))
        t4 = int(r15.get("T4", 0))

        cond = False
        if snr is not None and snr < self._thr.snr_degraded:
            cond = True
        if us is not None and us > self._thr.us_pwr_degraded:
            cond = True
        if unc > self._thr.uncorr_degraded:
            cond = True
        if (t4 >= 1) or (t3 >= 3):
            cond = True

        return {
            "condition": cond,
            "snr_min": snr,
            "us_power_max": us,
            "uncorr_rate_sum": unc,
            "t3_15m": t3,
            "t4_15m": t4,
        }

    def _handle_coordinator_update(self) -> None:
        # Only advance the streak on successful refreshes: a failed refresh
        # notifies listeners once with the previous poll's (stale) data.
        if self.coordinator.last_update_success:
            info = self._condition()
            self._streak = self._streak + 1 if info["condition"] else 0
        super()._handle_coordinator_update()

    @property
    def is_on(self) -> bool:
        return self._streak >= self._required

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        info = self._condition()
        info.update({"required_streak": self._required, "current_streak": self._streak})
        info.update(
            {
                "thr_snr_degraded": self._thr.snr_degraded,
                "thr_us_pwr_degraded": self._thr.us_pwr_degraded,
                "thr_uncorr_degraded": self._thr.uncorr_degraded,
            }
        )
        return info


class ArrisLinkCriticalBinary(ArrisBinaryBase):
    """
    Primary: sustained critical for ~WINDOW_DEGRADED_MINUTES.
    Condition if any of:
      - ds_snr_min < 30 dB
      - us_pwr_max > 54 dBmV
      - ds_uncorr_rate_sum > 10 1/s
      - T4 >= 1 in last 15 min
    """
    def __init__(self, entry: ConfigEntry, coordinator: ArrisCoordinator, thr: Thresholds) -> None:
        super().__init__(entry, coordinator)
        self._thr = thr
        self._attr_unique_id = f"arris_link_critical_{entry.entry_id}"
        self._attr_name = "Link critical"

        self._streak: int = 0
        self._required = max(
            1,
            int(WINDOW_DEGRADED_MINUTES * 60 / max(5, coordinator.update_interval.total_seconds())),
        )

    def _condition(self) -> Dict[str, Any]:
        snr = _ds_snr_min(self.coordinator)
        us = _us_pwr_max(self.coordinator)
        unc = _ds_uncorr_rate_sum(self.coordinator)
        r15 = self.coordinator.data.rolling_events_15m or {}
        t4 = int(r15.get("T4", 0))

        cond = False
        if snr is not None and snr < self._thr.snr_critical:
            cond = True
        if us is not None and us > self._thr.us_pwr_critical:
            cond = True
        if unc > self._thr.uncorr_critical:
            cond = True
        if t4 >= 1:
            cond = True

        return {
            "condition": cond,
            "snr_min": snr,
            "us_power_max": us,
            "uncorr_rate_sum": unc,
            "t4_15m": t4,
        }

    def _handle_coordinator_update(self) -> None:
        # Only advance the streak on successful refreshes: a failed refresh
        # notifies listeners once with the previous poll's (stale) data.
        if self.coordinator.last_update_success:
            info = self._condition()
            self._streak = self._streak + 1 if info["condition"] else 0
        super()._handle_coordinator_update()

    @property
    def is_on(self) -> bool:
        return self._streak >= self._required

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        info = self._condition()
        info.update({"required_streak": self._required, "current_streak": self._streak})
        info.update(
            {
                "thr_snr_critical": self._thr.snr_critical,
                "thr_us_pwr_critical": self._thr.us_pwr_critical,
                "thr_uncorr_critical": self._thr.uncorr_critical,
            }
        )
        return info


async def async_setup_entry(hass, entry: ConfigEntry, async_add_entities):
    coordinator: ArrisCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    def _opt(key: str, default: float) -> float:
        try:
            return float(entry.options.get(key, default))
        except (TypeError, ValueError):
            return default

    # Options-flow changes trigger an entry reload, so edits apply without an HA restart.
    thr = Thresholds(
        snr_degraded=_opt(CONF_THR_DS_SNR_DEGRADED, THRESH_DS_SNR_DEGRADED),
        snr_critical=_opt(CONF_THR_DS_SNR_CRITICAL, THRESH_DS_SNR_CRITICAL),
        us_pwr_degraded=_opt(CONF_THR_US_PWR_DEGRADED, THRESH_US_PWR_DEGRADED),
        us_pwr_critical=_opt(CONF_THR_US_PWR_CRITICAL, THRESH_US_PWR_CRITICAL),
        uncorr_degraded=_opt(CONF_THR_UNCORR_DEGRADED, THRESH_DS_UNCORR_RATE_DEGRADED),
        uncorr_critical=_opt(CONF_THR_UNCORR_CRITICAL, THRESH_DS_UNCORR_RATE_CRITICAL),
    )

    async_add_entities(
        [
            ArrisRangingIssuesBinary(entry, coordinator),
            ArrisChannelMapChangedBinary(entry, coordinator),
            ArrisLinkDegradedBinary(entry, coordinator, thr),
            ArrisLinkCriticalBinary(entry, coordinator, thr),
        ],
        update_before_add=False,
    )
