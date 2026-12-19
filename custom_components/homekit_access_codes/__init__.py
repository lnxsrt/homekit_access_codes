"""HomeKit lock access codes.

Manage keypad access codes on HomeKit locks that expose the Access Code
service (0x260), over Thread or Bluetooth, through homekit_controller.

One config entry per lock. Each access code on the lock is a subentry that
holds a label and the lock's identifier for it -- never the code itself.
Removing a subentry deletes that code from the lock.
"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.helper_integration import async_remove_helper_devices
from homeassistant.helpers.typing import ConfigType

from .client import AccessCodeClient, find_access_code_iids
from .const import CONF_HKID, DOMAIN, SUBENTRY_CODE, SUBENTRY_LOCK
from .coordinator import AccessCodeCoordinator, AccessCodesConfigEntry, scan_interval
from .entity import find_lock_device
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BUTTON, Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register service actions. Locks themselves are set up from the UI."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: AccessCodesConfigEntry) -> bool:
    """Set up one lock."""
    client = AccessCodeClient(hass, entry.data[CONF_HKID])
    if not client.available or find_access_code_iids(client.device) is None:
        # homekit_controller may still be connecting; HA retries.
        raise ConfigEntryNotReady(f"Lock {entry.title} is not available yet")

    coordinator = AccessCodeCoordinator(hass, entry, client)
    # A first read can fail for reasons a retry will not fix (a sleeping lock).
    # Let the entry load and show that on the entities instead of blocking.
    await coordinator.async_refresh()
    if not coordinator.last_update_success:
        _LOGGER.warning(
            "Initial access code read failed for %s: %s. The entry will still load; "
            "press Refresh access codes once the lock is reachable",
            entry.title,
            coordinator.last_exception,
        )
    entry.runtime_data = coordinator

    _async_remove_stray_lock_subentry(hass, entry)

    # adopt whatever is already on the lock, then keep doing so on every read
    _async_reconcile_subentries(hass, entry)
    entry.async_on_unload(coordinator.async_add_listener(lambda: _async_reconcile_subentries(hass, entry)))

    coordinator.subentry_snapshot = _subentry_identifiers(entry)

    if (lock_device := find_lock_device(hass, client)) is not None:
        # Before 2026.8 our entities joined homekit_controller's device directly.
        # The single-owner device migration left this entry with its own copy of
        # that device; remove it and move the entities back to the real one.
        async_remove_helper_devices(
            hass, helper_config_entry_id=entry.entry_id, source_device_id=lock_device.id
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AccessCodesConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


def _subentry_identifiers(entry: AccessCodesConfigEntry) -> dict[str, int | None]:
    return {
        subentry_id: subentry.data.get("identifier")
        for subentry_id, subentry in entry.subentries.items()
        if subentry.subentry_type == SUBENTRY_CODE
    }


@callback
def _async_reconcile_subentries(hass: HomeAssistant, entry: AccessCodesConfigEntry) -> None:
    """Give every code on the lock a subentry.

    The lock is the source of truth. Codes added from Apple Home or the keypad,
    or present before this integration was set up, are adopted with a generic
    name the user can rename. Subentries whose identifier is no longer on the
    lock are deliberately left alone -- deleting someone's labels because a read
    came back short would be far worse than showing a stale one.
    """
    coordinator = entry.runtime_data
    if not coordinator.last_update_success or coordinator.data is None:
        return

    on_lock = coordinator.data.identifiers
    known = set(_subentry_identifiers(entry).values())
    hkid = entry.data[CONF_HKID]

    if not coordinator.suppress_adoption:
        for identifier in on_lock:
            if identifier in known:
                continue
            try:
                hass.config_entries.async_add_subentry(
                    entry,
                    ConfigSubentry(
                        data={"identifier": identifier},
                        subentry_type=SUBENTRY_CODE,
                        title=f"Code {identifier}",
                        unique_id=f"{hkid}:{identifier}",
                    ),
                )
            except Exception as err:
                _LOGGER.debug("Could not adopt access code %s: %s", identifier, err)
            else:
                _LOGGER.info(
                    "Adopted access code %s on %s; rename it from the integration page",
                    identifier,
                    entry.title,
                )

    # Deliberately outside the suppress_adoption guard: if the lock drops a code
    # by itself, this is the only thing that reports it, and it is most likely
    # to happen right after an add.
    orphaned = sorted(i for i in known if i is not None and i not in on_lock)
    if orphaned:
        _LOGGER.warning(
            "%s no longer reports access code(s) %s, but entries for them remain. "
            "Home Assistant did not delete these - the lock dropped them, or another "
            "controller removed them",
            entry.title,
            ", ".join(str(i) for i in orphaned),
        )


@callback
def _async_remove_stray_lock_subentry(hass: HomeAssistant, entry: AccessCodesConfigEntry) -> None:
    """Clean up the "lock" subentry an early version created.

    Safe to delete this function once no installs carry one.
    """
    for subentry_id, subentry in list(entry.subentries.items()):
        if subentry.subentry_type != SUBENTRY_LOCK:
            continue
        try:
            hass.config_entries.async_remove_subentry(entry, subentry_id)
        except Exception as err:
            _LOGGER.debug("Could not remove the stray lock subentry: %s", err)
        else:
            _LOGGER.info("Removed the leftover lock grouping from %s", entry.title)


async def _async_entry_updated(hass: HomeAssistant, entry: AccessCodesConfigEntry) -> None:
    """React to subentry removals and option changes.

    Home Assistant has no callback for a removed subentry, so removals are
    found by comparing against the identifiers seen last time. The snapshot
    lives on this entry's own coordinator, so a removal can only ever be
    applied to the lock it came from.
    """
    coordinator = entry.runtime_data
    previous = coordinator.subentry_snapshot
    current = _subentry_identifiers(entry)
    coordinator.subentry_snapshot = current

    removed = sorted(
        identifier
        for subentry_id, identifier in previous.items()
        if subentry_id not in current and identifier is not None
    )
    if removed:
        _LOGGER.info(
            "Access code entries removed from %s; deleting codes %s from the lock", entry.title, removed
        )

    for identifier in removed:
        try:
            await coordinator.client.remove_code(identifier)
        except HomeAssistantError as err:
            # The code may already be gone from the lock; the subentry is still
            # removed either way, so log rather than resurrect it.
            _LOGGER.warning(
                "Removed the entry for access code %s but could not delete it from %s: %s",
                identifier,
                entry.title,
                err,
            )

    if scan_interval(entry) != coordinator.update_interval:
        hass.config_entries.async_schedule_reload(entry.entry_id)
    elif removed:
        await coordinator.async_refresh()
