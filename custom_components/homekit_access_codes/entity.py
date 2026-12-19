"""Shared entity plumbing for HomeKit access code platforms.

Entities attach to the device homekit_controller created for the lock, so the
access code controls sit alongside the lock, battery and identify entities.

Since Home Assistant 2026.8 a device belongs to a single config entry, so this
integration links its entities to that device (entity.device_entry) rather
than declaring the device's identifiers, which would create a copy of it.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .client import AccessCodeClient
from .const import DOMAIN, HOMEKIT_DOMAIN
from .coordinator import AccessCodeCoordinator

_LOGGER = logging.getLogger(__name__)


def _candidate_ids(client: AccessCodeClient) -> set[str]:
    """Every string that could identify this lock in the device registry.

    Covers the current form ("<hkid>:aid:<aid>"), the legacy forms
    homekit_controller migrates from ("<hkid>_<aid>", and bare "<hkid>" for the
    primary accessory), and the serial number.
    """
    aid = client.iids.aid
    hkid = client.hkid
    wanted = {f"{hkid}:aid:{aid}", f"{hkid}_{aid}"}
    if aid == 1:
        wanted.add(hkid)
    if serial := getattr(client.accessory(), "serial_number", None):
        wanted.add(str(serial))
    return {value.casefold() for value in wanted}


def find_lock_device(hass: HomeAssistant, client: AccessCodeClient) -> dr.DeviceEntry | None:
    """The device registry entry homekit_controller made for this lock.

    Only devices belonging to the lock's homekit_controller config entry are
    considered. Identifiers are treated as (domain, *values) rather than a
    fixed-size tuple, since legacy entries have more than two parts.
    """
    hk_entry = getattr(client.device, "config_entry", None)
    if hk_entry is None:
        return None
    wanted = _candidate_ids(client)
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), hk_entry.entry_id):
        for identifier in device.identifiers:
            if not isinstance(identifier, (tuple, list)) or len(identifier) < 2:
                continue
            domain, *values = identifier
            if str(domain).startswith(HOMEKIT_DOMAIN) and any(str(v).casefold() in wanted for v in values):
                return device
    return None


def _standalone_device_info(coordinator: AccessCodeCoordinator) -> DeviceInfo:
    """A device of our own, used only if homekit_controller's cannot be found."""
    accessory = coordinator.client.accessory()
    details: dict[str, Any] = {"name": getattr(accessory, "name", None) or coordinator.config_entry.title}
    for key, attr in (
        ("manufacturer", "manufacturer"),
        ("model", "model"),
        ("sw_version", "firmware_revision"),
        ("hw_version", "hardware_revision"),
        ("serial_number", "serial_number"),
    ):
        if value := getattr(accessory, attr, None):
            details[key] = value
    return DeviceInfo(identifiers={(DOMAIN, coordinator.client.hkid)}, **details)


class AccessCodeEntity(CoordinatorEntity[AccessCodeCoordinator]):
    """Base for every access code entity: attaches to the lock's device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: AccessCodeCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_translation_key = key
        if (device := find_lock_device(coordinator.hass, coordinator.client)) is not None:
            self.device_entry = device
        else:
            _LOGGER.debug(
                "No homekit_controller device found for %s (looked for %s); creating a standalone device",
                coordinator.config_entry.title,
                ", ".join(sorted(_candidate_ids(coordinator.client))),
            )
            self._attr_device_info = _standalone_device_info(coordinator)
