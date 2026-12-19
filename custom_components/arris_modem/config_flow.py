from __future__ import annotations

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback

from .const import (
    DOMAIN,
    CONF_HOST,
    CONF_SCAN_INTERVAL,
    CONF_TIMEOUT,
    CONF_ENABLE_RATES,
    CONF_THR_DS_SNR_DEGRADED,
    CONF_THR_DS_SNR_CRITICAL,
    CONF_THR_US_PWR_DEGRADED,
    CONF_THR_US_PWR_CRITICAL,
    CONF_THR_UNCORR_DEGRADED,
    CONF_THR_UNCORR_CRITICAL,
    DEFAULT_HOST,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_TIMEOUT,
    DEFAULT_ENABLE_RATES,
    THRESH_DS_SNR_DEGRADED,
    THRESH_DS_SNR_CRITICAL,
    THRESH_US_PWR_DEGRADED,
    THRESH_US_PWR_CRITICAL,
    THRESH_DS_UNCORR_RATE_DEGRADED,
    THRESH_DS_UNCORR_RATE_CRITICAL,
)

# options key -> hardcoded default used when the option was never set
THRESHOLD_DEFAULTS = {
    CONF_THR_DS_SNR_DEGRADED: THRESH_DS_SNR_DEGRADED,
    CONF_THR_DS_SNR_CRITICAL: THRESH_DS_SNR_CRITICAL,
    CONF_THR_US_PWR_DEGRADED: THRESH_US_PWR_DEGRADED,
    CONF_THR_US_PWR_CRITICAL: THRESH_US_PWR_CRITICAL,
    CONF_THR_UNCORR_DEGRADED: THRESH_DS_UNCORR_RATE_DEGRADED,
    CONF_THR_UNCORR_CRITICAL: THRESH_DS_UNCORR_RATE_CRITICAL,
}

# Hard floor matches the coordinator's device-safety clamp (polling these
# modems faster crashes them) - validated here so the user gets feedback
# instead of a silently clamped value.
SCAN_INTERVAL_SCHEMA = vol.All(vol.Coerce(int), vol.Range(min=30))

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST, default=DEFAULT_HOST): str,
        vol.Required(CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL): SCAN_INTERVAL_SCHEMA,
        vol.Required(CONF_TIMEOUT, default=DEFAULT_TIMEOUT): vol.Coerce(float),
        vol.Required(CONF_ENABLE_RATES, default=DEFAULT_ENABLE_RATES): bool,
    }
)


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=STEP_USER_SCHEMA)

        # use host as unique id so you can't add duplicates by accident
        await self.async_set_unique_id(user_input[CONF_HOST])
        self._abort_if_unique_id_configured()

        return self.async_create_entry(
            title=f"ARRIS Modem {user_input[CONF_HOST]}",
            data=user_input,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        # self.config_entry is provided by the OptionsFlow base class
        # (assigning it manually is an error since HA 2025.12)
        return OptionsFlowHandler()


class OptionsFlowHandler(config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        def _current(key, fallback):
            return self.config_entry.options.get(key, self.config_entry.data.get(key, fallback))

        schema_dict = {
            vol.Required(CONF_SCAN_INTERVAL, default=_current(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)): SCAN_INTERVAL_SCHEMA,
            vol.Required(CONF_TIMEOUT, default=_current(CONF_TIMEOUT, DEFAULT_TIMEOUT)): vol.Coerce(float),
            vol.Required(CONF_ENABLE_RATES, default=_current(CONF_ENABLE_RATES, DEFAULT_ENABLE_RATES)): bool,
        }
        for key, default in THRESHOLD_DEFAULTS.items():
            schema_dict[vol.Required(key, default=_current(key, default))] = vol.Coerce(float)
        schema = vol.Schema(schema_dict)

        if user_input is None:
            return self.async_show_form(step_id="init", data_schema=schema)

        return self.async_create_entry(title="", data=user_input)
