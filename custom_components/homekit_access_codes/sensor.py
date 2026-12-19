"""Sensor showing how many access codes a HomeKit lock is holding.

Deliberately one entity per lock, not one per code. The lock does not report
which code was used to unlock, so per-code entities would add clutter without
enabling anything. Code values are never stored here -- identifiers only.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import AccessCodesConfigEntry
from .entity import AccessCodeEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AccessCodesConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([AccessCodeCountSensor(entry)])


class AccessCodeCountSensor(AccessCodeEntity, SensorEntity):
    """Number of access codes currently programmed on the lock."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "codes"

    def __init__(self, entry: AccessCodesConfigEntry) -> None:
        super().__init__(entry.runtime_data, "access_codes")
        # unchanged from earlier versions so existing entities keep their ids
        self._attr_unique_id = f"{DOMAIN}_{entry.data['hkid']}_count"

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data
        return data.count if data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        if data is None:
            return {}
        return {
            "identifiers": data.identifiers,
            "slots_free": data.slots_free,
            "max_codes": data.max_codes,
            "min_length": data.min_length,
            "max_length": data.max_length,
            "configuration_state": data.configuration_state,
        }
