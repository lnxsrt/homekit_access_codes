"""Refresh button.

Adding and removing codes happens through config subentries, where the code is
typed into a flow form and never enters the state machine. There is no add or
remove button here by design.
"""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import AccessCodesConfigEntry
from .entity import AccessCodeEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AccessCodesConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([RefreshAccessCodesButton(entry)])


class RefreshAccessCodesButton(AccessCodeEntity, ButtonEntity):
    """Re-read the code inventory from the lock.

    Useful when codes may have changed outside Home Assistant, or after the lock has
    been unreachable. Polling is off by default so this is the manual path.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: AccessCodesConfigEntry) -> None:
        super().__init__(entry.runtime_data, "refresh_access_codes")
        # unchanged from earlier versions so existing entities keep their ids
        self._attr_unique_id = f"{DOMAIN}_{entry.data['hkid']}_refresh"

    @property
    def available(self) -> bool:
        """Always available.

        CoordinatorEntity ties availability to the last update succeeding,
        which is backwards here: a failed read is exactly when someone wants to
        retry.
        """
        return True

    async def async_press(self) -> None:
        await self.coordinator.async_refresh()
        if not self.coordinator.last_update_success:
            raise HomeAssistantError(
                f"Could not read access codes from {self.coordinator.config_entry.title}: "
                f"{self.coordinator.last_exception}"
            )
