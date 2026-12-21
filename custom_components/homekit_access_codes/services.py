"""Service actions for HomeKit Access Codes.

These work on any homekit_controller device with an Access Code service,
whether or not it has been added as a config entry here. The lock is the
source of truth: this integration never stores codes. LIST returns
identifiers and READ discloses a code on demand.

    discover      diagnostics: which devices support access codes
    get_config    the lock's length limits and capacity
    list_codes    identifiers currently programmed (admin only)
    read_code     disclose one code by identifier (admin only)
    add_code      program a new code (admin only)
    remove_code   delete a code by identifier (admin only)
    refresh       re-read every configured lock

Home Assistant itself records the data of every action call in its database,
so a code passed to add_code is kept there until it is purged. The add form on
the integration page does not have that problem.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.service import async_register_admin_service
import voluptuous as vol

from .access_code import AccessCode
from .client import AccessCodeClient, inventory, select_lock
from .code_entries import forget_code
from .const import ATTR_CODE, ATTR_DEVICE, ATTR_IDENTIFIER, DOMAIN, HOMEKIT_DOMAIN, MAX_IDENTIFIER
from .coordinator import AccessCodeCoordinator

DEVICE_SCHEMA = vol.Schema({vol.Optional(ATTR_DEVICE): cv.string})

IDENTIFIER_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_IDENTIFIER): vol.All(vol.Coerce(int), vol.Range(min=0, max=MAX_IDENTIFIER)),
        vol.Optional(ATTR_DEVICE): cv.string,
    }
)

ADD_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CODE): vol.All(cv.string, vol.Match(r"[0-9]+\Z")),
        vol.Optional(ATTR_DEVICE): cv.string,
    }
)


def coordinator_for(hass: HomeAssistant, hkid: str) -> AccessCodeCoordinator | None:
    """The loaded coordinator for a lock, if it has been set up here."""
    entry = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, hkid)
    if entry is None or entry.state is not ConfigEntryState.LOADED:
        return None
    return entry.runtime_data


async def refresh_lock(hass: HomeAssistant, hkid: str) -> None:
    """Re-read a lock right after we changed it.

    Uses async_refresh rather than async_request_refresh: the latter is
    debounced, so the sensor would still report the pre-change count for
    several seconds after an add or remove. Only this lock is touched.
    """
    if (coordinator := coordinator_for(hass, hkid)) is not None:
        await coordinator.async_refresh()


def _forget_if_not_loaded(hass: HomeAssistant, hkid: str, identifier: int | None) -> None:
    """Drop the record of a code when there is no coordinator to do it."""
    entry = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, hkid)
    if (
        entry is not None
        and identifier is not None
        and entry.state not in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS)
    ):
        forget_code(hass, entry, identifier)


async def _with_state(
    client: AccessCodeClient, operation: Callable[[], Awaitable[AccessCode]]
) -> tuple[AccessCode, dict[str, Any]]:
    """Run an operation and report the Configuration State before and after."""
    before = await client.configuration_state()
    result = await operation()
    after = await client.configuration_state()
    return result, {
        "configuration_state_before": before,
        "configuration_state_after": after,
        "changed": before != after if None not in (before, after) else None,
    }


async def _discover(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    registry = dr.async_get(hass)
    registry_entries = [
        {
            "name": device.name,
            "identifiers": sorted(f"{i[0]}={'|'.join(str(v) for v in i[1:])}" for i in device.identifiers),
        }
        for hk_entry in hass.config_entries.async_entries(HOMEKIT_DOMAIN)
        for device in dr.async_entries_for_config_entry(registry, hk_entry.entry_id)
    ]
    rows = inventory(hass)
    return {
        "count": len(rows),
        "device_registry_homekit_entries": registry_entries,
        "devices": [
            {
                "name": r.name,
                "key": r.hkid,
                "transport": r.transport,
                "supports_access_codes": r.supports_access_codes,
                "iids": r.iids.as_dict() if r.iids else None,
                **({"error": r.error} if r.error else {}),
            }
            for r in rows
        ],
    }


async def _get_config(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    client = select_lock(hass, call.data.get(ATTR_DEVICE))
    cfg = await client.read_configuration()
    return {
        "device": client.name,
        "transport": client.transport,
        "iids": client.iids.as_dict(),
        "character_set": cfg.character_set,
        "min_length": cfg.min_length,
        "max_length": cfg.max_length,
        "max_codes": cfg.max_codes,
    }


async def _list_codes(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    client = select_lock(hass, call.data.get(ATTR_DEVICE))
    operation, codes = await client.list_codes()
    withheld = bool(codes) and all(c.code is None for c in codes)
    return {
        "device": client.name,
        "operation_echo": operation.name if operation else None,
        "count": len(codes),
        "codes_withheld_by_lock": withheld,
        **({"note": "This lock returns identifiers only. Use read_code for details."} if withheld else {}),
        "codes": [
            {"identifier": c.identifier, "code": c.code, "flags": c.flags, "status": c.status_text}
            for c in codes
        ],
    }


async def _read_code(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    client = select_lock(hass, call.data.get(ATTR_DEVICE))
    entry, width = await client.read_code(call.data[ATTR_IDENTIFIER])
    return {
        "device": client.name,
        "identifier": entry.identifier,
        "code": entry.code,
        "code_returned": entry.code is not None,
        "flags": entry.flags,
        "status": entry.status_text,
        "identifier_width": width,
    }


async def _add_code(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    client = select_lock(hass, call.data.get(ATTR_DEVICE))
    coordinator = coordinator_for(hass, client.hkid)
    add = coordinator.async_add_code if coordinator else client.add_code
    entry, state = await _with_state(client, lambda: add(call.data[ATTR_CODE]))
    _forget_if_not_loaded(hass, client.hkid, entry.identifier)
    await refresh_lock(hass, client.hkid)
    return {
        "device": client.name,
        "identifier": entry.identifier,
        "flags": entry.flags,
        "status": entry.status_text,
        **state,
    }


async def _remove_code(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    client = select_lock(hass, call.data.get(ATTR_DEVICE))
    coordinator = coordinator_for(hass, client.hkid)
    remove = coordinator.async_remove_code if coordinator else client.remove_code
    entry, state = await _with_state(client, lambda: remove(call.data[ATTR_IDENTIFIER]))
    _forget_if_not_loaded(hass, client.hkid, entry.identifier)
    await refresh_lock(hass, client.hkid)
    return {
        "device": client.name,
        "identifier": entry.identifier,
        "status": entry.status_text,
        **state,
    }


async def _refresh(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise HomeAssistantError(
            "No locks are set up yet. Add the HomeKit Access Codes integration from Settings > Devices & services."
        )
    out: dict[str, Any] = {}
    failed: list[str] = []
    for entry in entries:
        coordinator: AccessCodeCoordinator = entry.runtime_data
        await coordinator.async_refresh()
        if coordinator.last_update_success:
            out[entry.title] = coordinator.data.as_dict()
        else:
            # coordinator.data still holds the previous read; do not pass it off as new
            failed.append(f"{entry.title}: {coordinator.last_exception}")
    if failed:
        raise HomeAssistantError(f"Could not read access codes from {'; '.join(failed)}")
    return {"locks": out}


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the integration's service actions."""
    # Admin only: anything that can disclose or change a code. Some locks include
    # the codes themselves in their list.
    for name, handler, schema, supports_response, admin_only in (
        ("discover", _discover, vol.Schema({}), SupportsResponse.ONLY, False),
        ("get_config", _get_config, DEVICE_SCHEMA, SupportsResponse.ONLY, False),
        ("list_codes", _list_codes, DEVICE_SCHEMA, SupportsResponse.ONLY, True),
        ("read_code", _read_code, IDENTIFIER_SCHEMA, SupportsResponse.ONLY, True),
        ("add_code", _add_code, ADD_SCHEMA, SupportsResponse.OPTIONAL, True),
        ("remove_code", _remove_code, IDENTIFIER_SCHEMA, SupportsResponse.OPTIONAL, True),
        ("refresh", _refresh, vol.Schema({}), SupportsResponse.OPTIONAL, False),
    ):

        async def _handle(call: ServiceCall, handler: Any = handler) -> ServiceResponse:
            return await handler(hass, call)

        if admin_only:
            async_register_admin_service(
                hass, DOMAIN, name, _handle, schema=schema, supports_response=supports_response
            )
        else:
            hass.services.async_register(
                DOMAIN, name, _handle, schema=schema, supports_response=supports_response
            )
