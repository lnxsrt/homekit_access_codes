"""Config flow for HomeKit Access Codes.

One config entry per lock. Each access code is a subentry: the label is stored,
the code itself is not. The code is typed into the subentry form, written to
the lock, and discarded -- flow input never reaches the state machine, the
recorder, or .storage.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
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
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import voluptuous as vol

from .client import LockRefusedError, inventory
from .const import (
    ATTR_IDENTIFIER,
    CONF_CODE,
    CONF_HKID,
    CONF_LABEL,
    DOMAIN,
    MIN_SCAN_INTERVAL,
    SUBENTRY_CODE,
)
from .coordinator import AccessCodeCoordinator

_LOGGER = logging.getLogger(__name__)


class AccessCodeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Pick a lock that exposes the HomeKit Access Code service."""

    VERSION = 2
    MINOR_VERSION = 1

    async def _async_create_for(self, hkid: str, name: str) -> ConfigFlowResult:
        await self.async_set_unique_id(hkid)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=name, data={CONF_HKID: hkid, CONF_SCAN_INTERVAL: 0})

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        configured = {entry.data.get(CONF_HKID) for entry in self._async_current_entries()}
        available = {
            row.hkid: row.name
            for row in inventory(self.hass)
            if row.supports_access_codes and row.hkid not in configured
        }

        if not available:
            return self.async_abort(reason="no_locks")

        if user_input is not None:
            hkid = user_input[CONF_HKID]
            return await self._async_create_for(hkid, available[hkid])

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
                            options=[{"value": key, "label": name} for key, name in available.items()],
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

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        current = self.config_entry.options.get(
            CONF_SCAN_INTERVAL, self.config_entry.data.get(CONF_SCAN_INTERVAL, 0)
        )
        if user_input is not None:
            current = int(user_input[CONF_SCAN_INTERVAL])
            if current == 0 or current >= MIN_SCAN_INTERVAL:
                return self.async_create_entry(data={CONF_SCAN_INTERVAL: current})
            errors[CONF_SCAN_INTERVAL] = "too_short"

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SCAN_INTERVAL, default=current): NumberSelector(
                        NumberSelectorConfig(
                            min=0, max=86400, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="s"
                        )
                    )
                }
            ),
            errors=errors,
            description_placeholders={"minimum": str(MIN_SCAN_INTERVAL)},
        )


class CodeSubentryFlow(ConfigSubentryFlow):
    """Add a named access code.

    No async_step_reconfigure on purpose. Home Assistant derives
    supports_reconfigure from whether that method exists, and renaming is all a
    reconfigure step could offer here -- the code lives on the lock and cannot
    be edited. Leaving it out leaves Home Assistant's built-in Rename as the
    single way to do it.
    """

    def _coordinator(self) -> AccessCodeCoordinator | None:
        entry = self._get_entry()
        if entry.state is not ConfigEntryState.LOADED:
            return None
        return entry.runtime_data

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Program a new code and remember only its label and identifier."""
        coordinator = self._coordinator()
        if coordinator is None:
            return self.async_abort(reason="not_loaded")

        data = coordinator.data
        free = data.slots_free if data else None
        if free == 0:
            return self.async_abort(reason="no_slots")

        errors: dict[str, str] = {}

        if user_input is not None:
            label = user_input[CONF_LABEL].strip()
            code = user_input[CONF_CODE].strip()
            try:
                added = await coordinator.async_add_code(code, will_be_named=True)
            except LockRefusedError as err:
                errors[CONF_CODE] = "rejected"
                _LOGGER.debug("Could not add access code: %s", err)
            except HomeAssistantError as err:
                # The lock may still have stored it, if only the reply got lost.
                errors["base"] = "cannot_connect"
                _LOGGER.debug("Could not add access code: %s", err)
            else:
                try:
                    await coordinator.async_refresh()
                finally:
                    coordinator.being_named.discard(added.identifier)
                return self.async_create_entry(
                    title=label or f"Code {added.identifier}",
                    data={ATTR_IDENTIFIER: added.identifier},
                    unique_id=f"{self._get_entry().data[CONF_HKID]}:{added.identifier}",
                )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LABEL): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Required(CONF_CODE): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                }
            ),
            errors=errors,
            description_placeholders={
                "min_length": str(data.min_length if data else 4),
                "max_length": str(data.max_length if data else 8),
                "slots_free": str(free) if free is not None else "?",
            },
        )
