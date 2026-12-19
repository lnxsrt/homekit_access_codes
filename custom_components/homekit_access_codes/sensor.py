"""Sensor showing how many access codes a HomeKit lock is holding.

Deliberately one entity per lock, not one per slot. The lock supports 50 codes
and does not report which code was used to unlock, so per-slot entities would
add clutter without enabling anything. Code values are never stored here --
identifiers only; use the read_code service to disclose a code on demand.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import CONF_HKID, DATA_COORDINATORS, DOMAIN, AccessCodeCoordinator
from .entity import (  # noqa: F401 - re-exported for tests
    AccessCodeEntity,
    _accessory,
    _candidate_suffixes,
    _find_lock_device,
    _resolve_device_info,
)

_LOGGER = logging.getLogger(__name__)

# homekit_controller registers its devices under this identifier domain, keyed
# by "<AccessoryPairingID>:aid:<aid>". Rather than reconstruct that string and
# hope it matches, we look the device up in the registry and reuse its exact
# identifiers -- that can't drift if the format ever changes.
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

    async_add_entities([AccessCodeCountSensor(hass, coordinator)])


class AccessCodeCountSensor(AccessCodeEntity, SensorEntity):
    """Number of access codes currently programmed on the lock."""

    _attr_icon = "mdi:dialpad"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "codes"
    _attr_has_entity_name = True

    def __init__(self, hass: HomeAssistant, coordinator: AccessCodeCoordinator) -> None:
        super().__init__(hass, coordinator)
        self._attr_unique_id = f"{DOMAIN}_{coordinator.key}_count"
        self._attr_name = "Access codes"

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data
        return data.get("count") if data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        return {
            "identifiers": data.get("identifiers", []),
            "slots_free": data.get("slots_free"),
            "max_codes": data.get("max_codes"),
            "min_length": data.get("min_length"),
            "max_length": data.get("max_length"),
            "configuration_state": data.get("configuration_state"),
        }
