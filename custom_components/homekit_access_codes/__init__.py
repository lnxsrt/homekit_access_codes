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
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.helper_integration import async_remove_helper_devices
from homeassistant.helpers.typing import ConfigType

from .client import AccessCodeClient, find_access_code_iids
from .code_entries import (
    clear_removal_issue,
    entry_codes,
    pending_removals,
    track_codes,
    update_removal_issue,
)
from .const import ATTR_IDENTIFIER, CONF_HKID, DOMAIN, SUBENTRY_CODE, SUBENTRY_LOCK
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
    track_codes(hass, entry)
    client = AccessCodeClient(hass, entry.data[CONF_HKID])
    if not client.available or find_access_code_iids(client.device) is None:
        # Codes deleted while we were not running are still on the lock.
        update_removal_issue(hass, entry)
        # homekit_controller may still be connecting; HA retries.
        raise ConfigEntryNotReady(f"Lock {entry.title} is not available yet")

    coordinator = AccessCodeCoordinator(hass, entry, client)
    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))

    # A first read can fail for reasons a retry will not fix (a sleeping lock).
    # Let the entry load and show that on the entities instead of blocking.
    # This also deletes any code whose entry was deleted while not loaded.
    await coordinator.async_refresh()
    if not coordinator.last_update_success:
        _LOGGER.warning(
            "Initial access code read failed for %s: %s. The entry will still load; "
            "press Refresh access codes once the lock is reachable",
            entry.title,
            coordinator.last_exception,
        )

    _async_remove_stray_lock_subentry(hass, entry)

    # adopt whatever is already on the lock, then keep doing so on every read
    _async_reconcile_subentries(hass, entry)
    entry.async_on_unload(coordinator.async_add_listener(lambda: _async_reconcile_subentries(hass, entry)))

    if (lock_device := find_lock_device(hass, client)) is not None:
        # Before 2026.8 our entities joined homekit_controller's device directly.
        # The single-owner device migration left this entry with its own copy of
        # that device; remove it and move the entities back to the real one.
        async_remove_helper_devices(
            hass, helper_config_entry_id=entry.entry_id, source_device_id=lock_device.id
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AccessCodesConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: AccessCodesConfigEntry) -> None:
    """Removing the integration leaves the codes on the lock."""
    clear_removal_issue(hass, entry)


@callback
def _async_reconcile_subentries(hass: HomeAssistant, entry: AccessCodesConfigEntry) -> None:
    """Give every code on the lock a subentry.

    The lock is the source of truth. Codes added outside Home Assistant, or
    present before this integration was set up, are adopted with a generic
    name the user can rename. Subentries whose identifier is no longer on the
    lock are deliberately left alone -- deleting someone's labels because a read
    came back short would be far worse than showing a stale one.
    """
    coordinator = entry.runtime_data
    if not coordinator.last_update_success or coordinator.data is None:
        return

    on_lock = coordinator.data.identifiers
    known = entry_codes(entry)
    # Codes the user just deleted, that are about to be deleted from the lock
    # too, and codes a subentry flow is about to create an entry for.
    spoken_for = known.keys() | pending_removals(entry).keys() | coordinator.being_named

    for identifier in on_lock:
        if identifier in spoken_for:
            continue
        title = coordinator.names_to_restore.pop(identifier, f"Code {identifier}")
        try:
            hass.config_entries.async_add_subentry(
                entry,
                ConfigSubentry(
                    data={ATTR_IDENTIFIER: identifier},
                    subentry_type=SUBENTRY_CODE,
                    title=title,
                    unique_id=f"{entry.data[CONF_HKID]}:{identifier}",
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

    missing = known.keys() - set(on_lock)
    if newly_missing := sorted(missing - coordinator.reported_missing):
        _LOGGER.warning(
            "%s no longer reports access code(s) %s, but entries for them remain. "
            "Home Assistant did not delete these - the lock dropped them, or another "
            "controller removed them",
            entry.title,
            ", ".join(str(i) for i in newly_missing),
        )
    coordinator.reported_missing = missing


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
    """React to deleted subentries, renames and option changes.

    Home Assistant has no callback for a removed subentry, so removals are
    found by comparing against the codes this entry has kept track of. The
    refresh deletes them from the lock.
    """
    coordinator = entry.runtime_data
    track_codes(hass, entry)
    if scan_interval(entry) != coordinator.poll_interval:
        hass.config_entries.async_schedule_reload(entry.entry_id)
    elif pending_removals(entry) and not coordinator.updating_entry:
        await coordinator.async_refresh()
