"""Config flow for HomeKit Access Codes.

One config entry per lock. Each access code is a subentry: the label is stored,
the code itself is not. The code is typed into the subentry form, written to
the lock, and discarded -- flow input never reaches the state machine, the
recorder, or .storage.
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import (
    CONF_CODE,
    CONF_HKID,
    CONF_LABEL,
    DATA_COORDINATORS,
    DOMAIN,
    SUBENTRY_CODE,
    _inventory,
    async_add_code,
)
from .access_code import AccessCodeError

_LOGGER = logging.getLogger(__name__)


class AccessCodeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Pick a lock that exposes the HomeKit Access Code service."""

    VERSION = 2
    MINOR_VERSION = 1

    async def _async_create_for(self, hkid: str, name: str) -> ConfigFlowResult:
        await self.async_set_unique_id(hkid)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=name, data={CONF_HKID: hkid, CONF_SCAN_INTERVAL: 0}
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        configured = {
            entry.data.get(CONF_HKID) for entry in self._async_current_entries()
        }
        available = {
            row["key"]: row["name"]
            for row in _inventory(self.hass)
            if row["supports_access_codes"] and row["key"] not in configured
        }

        if not available:
            return self.async_abort(reason="no_locks")

        if user_input is not None:
            return await self._async_create_for(
                user_input[CONF_HKID], available[user_input[CONF_HKID]]
            )

        if len(available) == 1:
            # only one candidate, so do not make the user pick from a list of one
            hkid, name = next(iter(available.items()))
            return await self._async_create_for(hkid, name)

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HKID): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                {"value": key, "label": name}
                                for key, name in available.items()
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return AccessCodeOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_CODE: CodeSubentryFlow}


class AccessCodeOptionsFlow(OptionsFlow):
    """Polling is opt-in; 0 means refresh only after changes we make."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)

        current = self.config_entry.options.get(
            CONF_SCAN_INTERVAL, self.config_entry.data.get(CONF_SCAN_INTERVAL, 0)
        )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_SCAN_INTERVAL, default=current): vol.All(
                        vol.Coerce(int), vol.Range(min=0, max=86400)
                    )
                }
            ),
        )


class CodeSubentryFlow(ConfigSubentryFlow):
    """Add a named access code.

    No async_step_reconfigure on purpose. Home Assistant derives
    supports_reconfigure from whether that method exists, and renaming is all a
    reconfigure step could offer here -- the code lives on the lock and cannot
    be read back or edited. Leaving it out drops the redundant gear icon and
    leaves HA's built-in Rename in the overflow menu as the single way to do it.
    """

    def _coordinator(self) -> Any:
        entry = self._get_entry()
        store = self.hass.data.get(DOMAIN, {}).get(DATA_COORDINATORS, {})
        return store.get(entry.data[CONF_HKID])

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Program a new code and remember only its label and identifier."""
        coordinator = self._coordinator()
        if coordinator is None:
            return self.async_abort(reason="not_loaded")

        data = coordinator.data or {}
        free = data.get("slots_free")
        if free == 0:
            return self.async_abort(reason="no_slots")

        errors: dict[str, str] = {}

        if user_input is not None:
            label = user_input[CONF_LABEL].strip()
            code = user_input[CONF_CODE].strip()
            # Adding refreshes the coordinator, which would otherwise adopt the
            # new identifier as "Code N" before we can title it.
            coordinator.suppress_adoption = True
            try:
                result = await async_add_code(
                    self.hass, coordinator.device, coordinator.iids, code
                )
            except AccessCodeError as err:
                errors[CONF_CODE] = "rejected"
                _LOGGER.debug("Lock rejected a new code: %s", err.status.description)
            except HomeAssistantError as err:
                # Never surface the message verbatim: it can quote the code back.
                errors[CONF_CODE] = "rejected"
                _LOGGER.debug("Could not add access code: %s", err)
            else:
                identifier = result["identifier"]
                return self.async_create_entry(
                    title=label or f"Code {identifier}",
                    data={"identifier": identifier},
                    unique_id=f"{self._get_entry().data[CONF_HKID]}:{identifier}",
                )
            finally:
                coordinator.suppress_adoption = False

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LABEL): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                    vol.Required(CONF_CODE): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
            description_placeholders={
                "min_length": str(data.get("min_length", 4)),
                "max_length": str(data.get("max_length", 8)),
                "slots_free": str(free) if free is not None else "?",
            },
        )
