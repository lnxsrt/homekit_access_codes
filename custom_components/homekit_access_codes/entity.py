"""Shared entity plumbing for HomeKit access code platforms.

Every platform here attaches to the lock's own device registry entry so the
controls sit alongside the lock, battery and identify entities.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import DOMAIN, AccessCodeCoordinator

_LOGGER = logging.getLogger(__name__)

IDENTIFIER_DOMAIN = "homekit_controller:accessory-id"
HOMEKIT_DOMAIN = "homekit_controller"


def _candidate_suffixes(coordinator: AccessCodeCoordinator) -> set[str]:
    """Every string that could identify this lock in the device registry.

    Covers the current 2-tuple form ("<hkid>:aid:<aid>") and the legacy 3-tuple
    forms homekit_controller migrates from ("<hkid>_<aid>", and bare "<hkid>"
    for the primary accessory), plus the serial number.
    """
    aid = coordinator.iids.get("aid", 1)
    hkids = {
        value
        for value in (getattr(coordinator.device, "unique_id", None), coordinator.key)
        if value
    }

    wanted = set()
    for hkid in hkids:
        wanted.add(f"{hkid}:aid:{aid}")
        wanted.add(f"{hkid}_{aid}")
        if aid == 1:
            wanted.add(hkid)

    if serial := getattr(_accessory(coordinator), "serial_number", None):
        wanted.add(str(serial))

    return {value.casefold() for value in wanted}


def _find_lock_device(hass: HomeAssistant, coordinator: AccessCodeCoordinator) -> Any:
    """Locate the device registry entry homekit_controller made for this lock.

    Identifiers are not always 2-tuples: legacy homekit entries are 3-tuples,
    and other integrations have left longer ones in the registry. Treat each
    identifier as (domain, *values) rather than unpacking a fixed shape.
    """
    registry = dr.async_get(hass)
    wanted = _candidate_suffixes(coordinator)

    for device in registry.devices.values():
        for identifier in device.identifiers:
            if not isinstance(identifier, (tuple, list)) or len(identifier) < 2:
                continue
            domain, *values = identifier
            if not str(domain).startswith(HOMEKIT_DOMAIN):
                continue
            if any(str(value).casefold() in wanted for value in values):
                return device
    return None


def _accessory(coordinator: AccessCodeCoordinator) -> Any:
    """The Accessory object for this lock, for name/manufacturer/model."""
    aid = coordinator.iids.get("aid", 1)
    for source in (
        getattr(coordinator.device, "entity_map", None),
        getattr(getattr(coordinator.device, "pairing", None), "accessories", None),
    ):
        if source is None:
            continue
        try:
            return source.aid(aid)
        except Exception:  # noqa: BLE001
            continue
    return None


def _resolve_device_info(
    hass: HomeAssistant, coordinator: AccessCodeCoordinator
) -> tuple[DeviceInfo, bool]:
    """Return device info and whether it attaches to the lock's existing device.

    Always carries a name. Inheriting the name from an existing device only
    works if the merge actually happens, and when it does not the result is a
    device labelled "Unnamed device". Since the name we supply is the
    accessory's own name -- the same string homekit_controller uses -- setting
    it explicitly is safe whether we merge or stand alone. A name the user has
    set by hand still wins over it.
    """
    accessory = _accessory(coordinator)
    name = getattr(accessory, "name", None) or coordinator.device_name or "HomeKit lock"

    details: dict[str, Any] = {"name": name}
    for key, attr in (
        ("manufacturer", "manufacturer"),
        ("model", "model"),
        ("sw_version", "firmware_revision"),
        ("hw_version", "hardware_revision"),
        ("serial_number", "serial_number"),
    ):
        if value := getattr(accessory, attr, None):
            details[key] = value

    lock_device = _find_lock_device(hass, coordinator)
    if lock_device is not None:
        return DeviceInfo(identifiers=set(lock_device.identifiers), **details), True

    _LOGGER.debug(
        "No homekit_controller device found for %s (looked for %s); "
        "creating a standalone device",
        name,
        ", ".join(sorted(_candidate_suffixes(coordinator))),
    )
    return DeviceInfo(identifiers={(DOMAIN, coordinator.key)}, **details), False


class AccessCodeEntity(CoordinatorEntity[AccessCodeCoordinator]):
    """Base for every access code entity: attaches to the lock's device."""

    _attr_has_entity_name = True

    def __init__(self, hass: HomeAssistant, coordinator: AccessCodeCoordinator) -> None:
        super().__init__(coordinator)
        device_info, attached = _resolve_device_info(hass, coordinator)
        self._attr_device_info = device_info
        self._attr_attached_to_lock = attached

    @property
    def identifiers(self) -> list[int]:
        """Access code identifiers currently on the lock."""
        return list((self.coordinator.data or {}).get("identifiers", []))
