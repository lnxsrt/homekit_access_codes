"""Refresh button.

Adding and removing codes happens through config subentries, where the code is
typed into a flow form and never enters the state machine. There is no add or
remove button here by design.
"""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import CONF_HKID, DATA_COORDINATORS, DOMAIN, AccessCodeCoordinator
from .entity import AccessCodeEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    # One coordinator per lock, keyed by pairing id. Only add this entry's own
    # lock: the store is shared across entries, so iterating it would re-add
    # every other lock's entities each time another entry sets up.
    store: dict[str, AccessCodeCoordinator] = hass.data.get(DOMAIN, {}).get(DATA_COORDINATORS, {})
    coordinator = store.get(entry.data[CONF_HKID])
    if coordinator is None:
        return

    async_add_entities([RefreshAccessCodesButton(hass, coordinator)])


class RefreshAccessCodesButton(AccessCodeEntity, ButtonEntity):
    """Re-read the code inventory from the lock.

    Useful when codes are also managed from Apple Home, or after the lock has
    been unreachable. Polling is off by default so this is the manual path.
    """

    _attr_icon = "mdi:refresh"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hass: HomeAssistant, coordinator: AccessCodeCoordinator) -> None:
        super().__init__(hass, coordinator)
        self._attr_unique_id = f"{DOMAIN}_{coordinator.key}_refresh"
        self._attr_name = "Refresh access codes"

    @property
    def available(self) -> bool:
        """Always available.

        CoordinatorEntity ties availability to the last update succeeding,
        which is backwards here: a failed read is exactly when someone wants to
        retry. Staying available keeps the button usable when the lock has been
        asleep or out of range.
        """
        return True

    async def async_press(self) -> None:
        await self.coordinator.async_refresh()
        if not self.coordinator.last_update_success:
            raise HomeAssistantError(
                f"Could not read access codes from {self.coordinator.device_name}: "
                f"{self.coordinator.last_exception}"
            )
