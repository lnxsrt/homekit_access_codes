"""HomeKit lock access codes.

Manage keypad access codes on HomeKit locks that expose the Access Code
service (0x260), over Thread/CoAP.

This works by HAP "write with response": the controller writes a request to
the Access Code Control Point and the reply arrives in the response to that
same write. aiohomekit implements that only in its BLE transport, so this
component drives the CoAP connection directly.

The lock is the source of truth. Codes are never stored by Home Assistant --
LIST returns identifiers and READ discloses the code on demand.

Services:
    discover      diagnostics: which devices support access codes
    get_config    the lock's length limits and capacity
    list_codes    identifiers currently programmed
    read_code     disclose one code by identifier
    add_code      program a new code
    remove_code   delete a code by identifier
    refresh       re-read the sensor without changing anything
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta
from functools import partial
from typing import Any

import voluptuous as vol
from homeassistant.const import CONF_SCAN_INTERVAL, Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import access_code as ac

_LOGGER = logging.getLogger(__name__)

DOMAIN = "homekit_access_codes"
DATA_COORDINATORS = "coordinators"

PLATFORMS = [Platform.SENSOR, Platform.BUTTON]

CONF_HKID = "hkid"
CONF_LABEL = "label"
CONF_CODE = "code"
SUBENTRY_CODE = "code"
SUBENTRY_LOCK = "lock"
DATA_SUBENTRIES = "subentry_snapshots"

# Polling is opt-in. The lock is battery powered and a Thread child, and the
# code list only changes when someone changes it, so we refresh after our own
# writes rather than on a timer. Set scan_interval to also poll -- worth it if
# codes are also managed from Apple Home.
# Locks are added from the UI; polling lives in each entry's options.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

ATTR_DEVICE = "device"

ATTR_CODE = "code"
ATTR_IDENTIFIER = "identifier"

SERVICE_SCHEMA = vol.Schema({vol.Optional(ATTR_DEVICE): cv.string})

ADD_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CODE): vol.All(cv.string, vol.Match(r"^\d+$")),
        vol.Optional(ATTR_DEVICE): cv.string,
    }
)

REMOVE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_IDENTIFIER): vol.Coerce(int),
        vol.Optional(ATTR_DEVICE): cv.string,
    }
)

# HAP short IDs (the first 8 hex digits of the full UUID)
SERVICE_ACCESS_CODE = 0x260
CHAR_SUPPORTED_CONFIGURATION = 0x261
CHAR_CONTROL_POINT = 0x262
CHAR_CONFIGURATION_STATE = 0x263


def _short_id(uuid: str) -> int | None:
    """Reduce a HAP UUID to its short numeric id. Handles both full UUIDs
    and the abbreviated forms aiohomekit sometimes uses."""
    try:
        return int(str(uuid).split("-")[0], 16)
    except (ValueError, AttributeError):
        return None


def _find_known_devices(hass: HomeAssistant) -> dict[str, Any]:
    """Locate homekit_controller's live connections.

    HA has moved this around between releases, so try the documented location
    first and fall back to scanning config entry runtime data.
    """
    try:
        from homeassistant.components.homekit_controller.const import KNOWN_DEVICES

        devices = hass.data.get(KNOWN_DEVICES)
        if devices:
            return dict(devices)
    except ImportError:
        _LOGGER.debug("KNOWN_DEVICES not importable, falling back")

    found: dict[str, Any] = {}
    for entry in hass.config_entries.async_entries("homekit_controller"):
        runtime = getattr(entry, "runtime_data", None)
        if runtime is not None and hasattr(runtime, "pairing"):
            found[entry.unique_id or entry.entry_id] = runtime
    return found


def _device_name(device: Any, pairing: Any) -> str:
    """Best available human name.

    HKDevice does not reliably expose .name across HA versions, so fall back to
    the Accessory Information service in the accessory model itself.
    """
    for candidate in (getattr(device, "name", None), getattr(device, "title", None)):
        if candidate:
            return str(candidate)
    if pairing is not None:
        try:
            for accessory in pairing.accessories:
                if name := getattr(accessory, "name", None):
                    return str(name)
        except Exception:  # noqa: BLE001
            pass
    entry = getattr(device, "config_entry", None)
    if entry is not None and getattr(entry, "title", None):
        return str(entry.title)
    return "?"


def _inventory(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Every HomeKit device we can see, and whether it supports access codes."""
    rows: list[dict[str, Any]] = []
    for key, device in _find_known_devices(hass).items():
        pairing = getattr(device, "pairing", None)
        row: dict[str, Any] = {
            "key": str(key),
            "name": _device_name(device, pairing),
            "device": device,
            "iids": None,
            "supports_access_codes": False,
        }
        if pairing is not None:
            row["transport"] = getattr(getattr(pairing, "transport", None), "value", "?")
            try:
                row["iids"] = _find_access_code_service(pairing)
                row["supports_access_codes"] = True
            except HomeAssistantError:
                pass
            except Exception as err:  # noqa: BLE001 - never let one bad device hide the rest
                row["error"] = str(err)
        rows.append(row)
    return rows


def _describe(rows: list[dict[str, Any]]) -> str:
    return ", ".join(
        f"{r['name']}{' [access codes]' if r['supports_access_codes'] else ''}" for r in rows
    ) or "none"


def _select_device(hass: HomeAssistant, wanted: str | None) -> tuple[Any, dict[str, int]]:
    """Pick the target lock and return it with its Access Code iids.

    With no name given, choose the only device that actually exposes the
    Access Code service rather than whichever device happens to be first.
    """
    rows = _inventory(hass)
    if not rows:
        raise HomeAssistantError(
            "No homekit_controller devices found. Is the integration loaded? "
            "Try homekit_access_codes.discover."
        )

    if wanted:
        needle = wanted.lower()
        matches = [r for r in rows if needle in r["name"].lower() or needle in r["key"].lower()]
        if not matches:
            raise HomeAssistantError(
                f"No HomeKit device matching {wanted!r}. Known devices: {_describe(rows)}"
            )
        if len(matches) > 1:
            raise HomeAssistantError(
                f"{wanted!r} matched several devices: {_describe(matches)}. Be more specific."
            )
        row = matches[0]
        if not row["supports_access_codes"]:
            raise HomeAssistantError(
                f"{row['name']} does not expose a HomeKit Access Code service (0x260). "
                f"Devices that do: {_describe([r for r in rows if r['supports_access_codes']])}"
            )
        return row["device"], row["iids"]

    capable = [r for r in rows if r["supports_access_codes"]]
    if not capable:
        raise HomeAssistantError(
            "None of your HomeKit devices expose an Access Code service (0x260). "
            f"Seen: {_describe(rows)}. Run homekit_access_codes.discover for detail."
        )
    if len(capable) > 1:
        raise HomeAssistantError(
            f"Several devices support access codes: {_describe(capable)}. "
            "Pass the 'device' field to choose one."
        )
    return capable[0]["device"], capable[0]["iids"]


def _find_access_code_service(pairing: Any) -> dict[str, int]:
    """Return {aid, config_iid, control_iid, state_iid} for the Access Code service."""
    for accessory in pairing.accessories:
        for service in accessory.services:
            if _short_id(service.type) != SERVICE_ACCESS_CODE:
                continue
            iids: dict[str, int] = {"aid": accessory.aid}
            for char in service.characteristics:
                short = _short_id(char.type)
                if short == CHAR_SUPPORTED_CONFIGURATION:
                    iids["config_iid"] = char.iid
                elif short == CHAR_CONTROL_POINT:
                    iids["control_iid"] = char.iid
                elif short == CHAR_CONFIGURATION_STATE:
                    iids["state_iid"] = char.iid
            if "control_iid" in iids:
                return iids
    raise HomeAssistantError("This device does not expose a HomeKit Access Code service (0x260).")


def _redact(payload: bytes) -> str:
    """Hex for logging, with any embedded access code masked.

    Debug logs persist on disk, so a door code must never appear in one.
    """
    try:
        from aiohomekit.protocol.tlv import TLV

        out = []
        for type_, value in TLV.decode_bytes(payload):
            raw = bytes(value)
            if type_ in (ac.T_REQUEST, ac.T_RESPONSE):
                inner = []
                for sub_t, sub_v in TLV.decode_bytes(raw):
                    sub = bytes(sub_v)
                    inner.append(
                        f"{sub_t:02x}=<{len(sub)} digits redacted>"
                        if sub_t == ac.T_ACCESS_CODE
                        else f"{sub_t:02x}={sub.hex()}"
                    )
                out.append(f"{type_:02x}=[{' '.join(inner)}]")
            else:
                out.append(f"{type_:02x}={raw.hex()}")
        return " ".join(out)
    except Exception:  # noqa: BLE001
        return f"<{len(payload)} bytes>"


def _find_characteristic(pairing: Any, aid: int, iid: int) -> Any:
    """The Characteristic object for an iid (the BLE path needs the object)."""
    accessory = pairing.accessories.aid(aid)
    for service in accessory.services:
        if (char := service.get_char_by_iid(iid)) is not None:
            return char
    raise HomeAssistantError(f"Characteristic iid {iid} not found on accessory {aid}")


def _extract_response_value(raw: bytes) -> bytes:
    from aiohomekit.protocol.tlv import HAP_TLV, TLV

    if not raw:
        raise HomeAssistantError(
            "The lock accepted the write but returned an empty body. That usually means "
            "the return-response flag was not honoured."
        )
    inner = dict(TLV.decode_bytes(raw)).get(HAP_TLV.kTLVHAPParamValue)
    return bytes(inner) if inner else b""


async def _write_with_response_coap(pairing: Any, iid: int, request: bytes) -> bytes:
    """CoAP/Thread: post_all already surfaces the response body."""
    from aiohomekit.controller.coap.pdu import OpCode, PDUStatus

    await pairing._ensure_connected()
    results = await pairing.connection.enc_ctx.post_all(OpCode.CHAR_WRITE, [iid], [request])
    result = results[0]
    if isinstance(result, PDUStatus):
        raise HomeAssistantError(f"Lock rejected the control point write: {result.description}")
    return _extract_response_value(bytes(result or b""))


async def _write_with_response_ble(pairing: Any, aid: int, iid: int, request: bytes) -> bytes:
    """Bluetooth: _async_request hands back the PDU body directly.

    This mirrors what aiohomekit's own @operation_lock and
    @restore_connection_and_resume decorators do around a BLE request:

      * take the operation lock so we cannot interleave with Home Assistant's
        polling of the same accessory,
      * populate accessories and characteristics, which owns _config_lock and
        establishes the connection (calling _ensure_connected directly asserts
        on that lock and fails),
      * restore any subscriptions afterwards if connecting dropped them,
        otherwise state updates stop arriving.
    """
    from aiohomekit.pdu import OpCode

    if getattr(pairing, "_shutdown", False):
        raise HomeAssistantError("The Bluetooth pairing is shutting down")

    async with pairing._operation_lock:
        await pairing._populate_accessories_and_characteristics()
        try:
            char = _find_characteristic(pairing, aid, iid)
            raw = await pairing._async_request(OpCode.CHAR_WRITE, char, request)
        finally:
            if not getattr(pairing, "_shutdown", False) and getattr(
                pairing, "_restore_pending", False
            ):
                await pairing._async_restore_subscriptions()

    return _extract_response_value(bytes(raw or b""))


async def _write_with_response(pairing: Any, aid: int, iid: int, payload: bytes) -> bytes:
    """Write to a control point and return the accessory's response body.

    aiohomekit has no public API for this on either transport, so each one is
    driven directly. CoAP already receives the response bytes and discards
    them; BLE exposes them through its own request primitive.
    """
    from aiohomekit.protocol.tlv import HAP_TLV, TLV

    transport = getattr(getattr(pairing, "transport", None), "value", None)
    request = TLV.encode_list(
        [
            (HAP_TLV.kTLVHAPParamParamReturnResponse, bytearray(b"\x01")),
            (HAP_TLV.kTLVHAPParamValue, bytearray(payload)),
        ]
    )

    _LOGGER.debug("Control point write to iid %d over %s: %s", iid, transport, _redact(payload))

    if transport == "coap":
        return await _write_with_response_coap(pairing, iid, request)
    if transport == "ble":
        return await _write_with_response_ble(pairing, aid, iid, request)
    raise HomeAssistantError(
        f"Access codes are not supported over the {transport!r} transport "
        "(only Thread/CoAP and Bluetooth)."
    )


# Accessories whose advertised limits are wrong. The ThorBolt MK1 reports
# max_length 8, accepts an 8-digit code, returns success with an identifier,
# and the keypad even honours it -- then the lock discards it a few seconds
# later. 7 digits persist. Verified on firmware 0.13.76 over both Thread and
# Bluetooth. Remove this once the firmware is fixed.
MAX_LENGTH_QUIRKS: dict[tuple[str, str], int] = {
    ("Sleekpoint Innovations", "MK1"): 7,
}


def _apply_config_quirks(
    cfg: ac.SupportedConfiguration, accessory: Any
) -> ac.SupportedConfiguration:
    """Trim the lock's advertised limits to what it can actually keep."""
    key = (
        str(getattr(accessory, "manufacturer", "") or ""),
        str(getattr(accessory, "model", "") or ""),
    )
    limit = MAX_LENGTH_QUIRKS.get(key)
    if limit is None or cfg.max_length <= limit:
        return cfg

    _LOGGER.debug(
        "%s %s advertises codes up to %d digits but only keeps %d; capping",
        key[0],
        key[1],
        cfg.max_length,
        limit,
    )
    return replace(cfg, max_length=limit)


async def _read_supported_configuration(pairing: Any, aid: int, iid: int) -> ac.SupportedConfiguration:
    results = await pairing.get_characteristics([(aid, iid)])
    entry = results.get((aid, iid), {})
    if "value" not in entry:
        raise HomeAssistantError(f"Could not read supported configuration: {entry}")
    raw = entry["value"]
    data = bytes.fromhex(raw) if isinstance(raw, str) else bytes(raw)
    cfg = ac.decode_supported_configuration(data)

    try:
        accessory = pairing.accessories.aid(aid)
    except Exception:  # noqa: BLE001 - quirks are best effort
        return cfg
    return _apply_config_quirks(cfg, accessory)


async def _configuration_state(pairing: Any, aid: int, iids: dict[str, int]) -> int | None:
    """Read the Configuration State counter, which the lock bumps on change."""
    if "state_iid" not in iids:
        return None
    try:
        res = await pairing.get_characteristics([(aid, iids["state_iid"])])
        return res.get((aid, iids["state_iid"]), {}).get("value")
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Could not read configuration state: %s", err)
        return None


async def _run(pairing: Any, iids: dict[str, int], payload: bytes) -> ac.AccessCode:
    """Write one control point operation and return its single result entry."""
    response = await _write_with_response(pairing, iids["aid"], iids["control_iid"], payload)
    operation, codes = ac.decode_response(response)
    if operation is None:
        raise HomeAssistantError(
            f"The lock replied without an operation echo ({len(response)} bytes). "
            "Write-with-response may have stopped working."
        )
    if not codes:
        raise HomeAssistantError(
            f"The lock echoed {operation.name} but returned no result entry. "
            "The operation may not have been applied."
        )
    entry = codes[0]
    if not entry.ok:
        raise HomeAssistantError(f"Lock refused the {operation.name}: {entry.status_text}")
    return entry


async def async_add_code(
    hass: HomeAssistant, device: Any, iids: dict[str, int], code: str
) -> dict[str, Any]:
    """Program one access code. Shared by the service and the subentry flow."""
    pairing = device.pairing

    # fail locally before touching the lock
    cfg = await _read_supported_configuration(pairing, iids["aid"], iids["config_iid"])
    try:
        cfg.validate(code)
    except ac.AccessCodeError as err:
        raise HomeAssistantError(
            f"{err.status.description} (lock accepts {cfg.min_length}-{cfg.max_length} digits)"
        ) from err

    before = await _configuration_state(pairing, iids["aid"], iids)
    entry = await _run(pairing, iids, ac.encode_add_request(code))
    after = await _configuration_state(pairing, iids["aid"], iids)

    _LOGGER.info("Added access code, assigned identifier %d", entry.identifier)
    await _refresh_coordinator(hass, device)
    return {
        "device": _device_name(device, pairing),
        "identifier": entry.identifier,
        "flags": entry.flags,
        "status": entry.status_text,
        "configuration_state_before": before,
        "configuration_state_after": after,
        "changed": before != after if None not in (before, after) else None,
    }


async def add_code(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    device, iids = _select_device(hass, call.data.get(ATTR_DEVICE))
    return await async_add_code(hass, device, iids, call.data[ATTR_CODE])


async def async_remove_code(
    hass: HomeAssistant, device: Any, iids: dict[str, int], identifier: int
) -> dict[str, Any]:
    """Remove one access code. Shared by the service and the subentry listener."""
    pairing = device.pairing

    # Deletions are the one destructive thing this integration does, so record
    # who asked for them. Enable custom_components.homekit_access_codes: debug
    # to get the call site of any unexpected removal.
    if _LOGGER.isEnabledFor(logging.DEBUG):
        import traceback

        _LOGGER.debug(
            "Deleting access code %s from %s. Called from:\n%s",
            identifier,
            _device_name(device, pairing),
            "".join(traceback.format_stack(limit=8)[:-1]).rstrip(),
        )

    before = await _configuration_state(pairing, iids["aid"], iids)
    entry, _width = await _run_by_identifier(
        pairing, iids, ac.encode_remove_request, identifier
    )
    after = await _configuration_state(pairing, iids["aid"], iids)

    _LOGGER.info("Removed access code identifier %d", identifier)
    await _refresh_coordinator(hass, device)
    return {
        "device": _device_name(device, pairing),
        "identifier": entry.identifier,
        "status": entry.status_text,
        "configuration_state_before": before,
        "configuration_state_after": after,
        "changed": before != after if None not in (before, after) else None,
    }


async def remove_code(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    device, iids = _select_device(hass, call.data.get(ATTR_DEVICE))
    return await async_remove_code(hass, device, iids, call.data[ATTR_IDENTIFIER])


async def _run_by_identifier(
    pairing: Any, iids: dict[str, int], encoder, identifier: int
) -> tuple[ac.AccessCode, int]:
    """Run an identifier-based operation, retrying with a narrower encoding.

    The MK1 reports identifiers as 4-byte little-endian, so that is tried
    first. Other firmware uses a single byte; if the lock says the code does
    not exist, retry narrow before believing it.
    """
    last: ac.AccessCode | None = None
    for width in (4, 1):
        response = await _write_with_response(
            pairing, iids["aid"], iids["control_iid"], encoder(identifier, width)
        )
        operation, codes = ac.decode_response(response)
        if operation is None or not codes:
            raise HomeAssistantError(
                f"Lock returned no usable result ({len(response)} bytes, "
                f"{width}-byte identifier)."
            )
        last = codes[0]
        if last.status != ac.StatusCode.DOES_NOT_EXIST:
            return last, width
        _LOGGER.debug("Identifier %d not found with %d-byte encoding", identifier, width)
    assert last is not None
    raise HomeAssistantError(
        f"Lock reports no access code with identifier {identifier}. "
        "Run list_codes to see the identifiers it knows about."
    )


class AccessCodeCoordinator(DataUpdateCoordinator):
    """Keeps a lock's access code inventory fresh.

    Refreshed after our own writes; polling only if scan_interval is set.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        key: str,
        device: Any,
        iids: dict[str, int],
        name: str,
        scan_interval: timedelta | None,
        config_entry: ConfigEntry,
    ) -> None:
        # config_entry is required: async_config_entry_first_refresh refuses to
        # run without it as of HA 2025.11.
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} {name}",
            update_interval=scan_interval,
        )
        self.key = key
        self.device = device
        self.iids = iids
        self.device_name = name
        # Set while a subentry flow is adding a code, so reconciliation does not
        # adopt the new identifier under a generic name before the flow can
        # attach the name the user typed.
        self.suppress_adoption = False

    async def _async_update_data(self) -> dict[str, Any]:
        pairing = self.device.pairing
        try:
            cfg = await _read_supported_configuration(
                pairing, self.iids["aid"], self.iids["config_iid"]
            )
            response = await _write_with_response(
                pairing, self.iids["aid"], self.iids["control_iid"], ac.encode_list_request()
            )
            _operation, codes = ac.decode_response(response)
            state = await _configuration_state(pairing, self.iids["aid"], self.iids)
        except HomeAssistantError as err:
            raise UpdateFailed(str(err)) from err

        return {
            "count": len(codes),
            "identifiers": [c.identifier for c in codes],
            "configuration_state": state,
            "min_length": cfg.min_length,
            "max_length": cfg.max_length,
            "max_codes": cfg.max_codes,
            "slots_free": max(cfg.max_codes - len(codes), 0) if cfg.max_codes else None,
        }


async def _refresh_coordinator(hass: HomeAssistant, device: Any) -> None:
    """Refresh the coordinator for this device right after we changed something.

    Uses async_refresh rather than async_request_refresh: the latter is
    debounced, so the sensor would still report the pre-change count for
    several seconds after an add or remove.
    """
    store = hass.data.get(DOMAIN, {}).get(DATA_COORDINATORS, {})
    for coordinator in store.values():
        if coordinator.device is device or getattr(
            coordinator.device, "pairing", None
        ) is getattr(device, "pairing", None):
            await coordinator.async_refresh()
            return
    # No fallback to refreshing everything: touching locks we were not asked
    # about is how one lock's change ends up affecting another.
    _LOGGER.debug("No coordinator matched the device just changed; skipping refresh")


async def discover(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    """List every HomeKit device and whether it supports access codes."""
    from homeassistant.helpers import device_registry as dr

    registry = dr.async_get(hass)
    homekit_devices = [
        {
            "name": d.name,
            "identifiers": sorted(f"{i[0]}={'|'.join(str(v) for v in i[1:])}" for i in d.identifiers),
        }
        for d in registry.devices.values()
        if any(str(i[0]).startswith("homekit_controller") for i in d.identifiers)
    ]

    rows = _inventory(hass)
    return {
        "count": len(rows),
        "device_registry_homekit_entries": homekit_devices,
        "devices": [
            {
                "name": r["name"],
                "key": r["key"],
                "transport": r.get("transport", "?"),
                "supports_access_codes": r["supports_access_codes"],
                "iids": r["iids"],
                **({"error": r["error"]} if "error" in r else {}),
            }
            for r in rows
        ],
    }


async def get_config(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    """The lock's access code limits."""
    device, iids = _select_device(hass, call.data.get(ATTR_DEVICE))
    pairing = device.pairing
    cfg = await _read_supported_configuration(pairing, iids["aid"], iids["config_iid"])
    return {
        "device": _device_name(device, pairing),
        "transport": pairing.transport.value,
        "iids": iids,
        "character_set": cfg.character_set,
        "min_length": cfg.min_length,
        "max_length": cfg.max_length,
        "max_codes": cfg.max_codes,
    }


async def list_codes(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    """Identifiers currently programmed on the lock."""
    device, iids = _select_device(hass, call.data.get(ATTR_DEVICE))
    pairing = device.pairing

    response = await _write_with_response(
        pairing, iids["aid"], iids["control_iid"], ac.encode_list_request()
    )
    operation, codes = ac.decode_response(response)
    if operation is None:
        raise HomeAssistantError(
            f"The lock replied but did not echo an operation. Raw: {response.hex()}. "
            "Write-with-response may not be working."
        )

    withheld = bool(codes) and all(c.code is None for c in codes)
    return {
        "device": _device_name(device, pairing),
        "operation_echo": operation.name,
        "count": len(codes),
        "codes_withheld_by_lock": withheld,
        **(
            {"note": "This lock returns identifiers only. Use read_code for details."}
            if withheld
            else {}
        ),
        "raw_response": response.hex(),
        "codes": [
            {
                "identifier": c.identifier,
                "code": c.code,
                "flags": c.flags,
                "status": c.status_text,
            }
            for c in codes
        ],
    }


async def read_code(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    """Disclose one code by identifier."""
    device, iids = _select_device(hass, call.data.get(ATTR_DEVICE))
    pairing = device.pairing
    identifier = call.data[ATTR_IDENTIFIER]

    entry, width = await _run_by_identifier(
        pairing, iids, ac.encode_read_request_one, identifier
    )
    return {
        "device": _device_name(device, pairing),
        "identifier": entry.identifier,
        "code": entry.code,
        "code_returned": entry.code is not None,
        "flags": entry.flags,
        "status": entry.status_text,
        "identifier_width": width,
    }


async def refresh(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    """Re-read every lock's code inventory. Makes no changes."""
    store = hass.data.setdefault(DOMAIN, {}).setdefault(DATA_COORDINATORS, {})
    if not store:
        raise HomeAssistantError(
            "No locks are set up yet. Add the HomeKit Access Codes integration "
            "from Settings > Devices & Services."
        )
    out = {}
    for key, coordinator in store.items():
        await coordinator.async_refresh()
        out[coordinator.device_name or key] = coordinator.data
    return {"locks": out}


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register services. Locks themselves are configured via config entries."""
    hass.data.setdefault(DOMAIN, {}).setdefault(DATA_COORDINATORS, {})

    for name, handler, schema in (
        ("discover", discover, vol.Schema({})),
        ("get_config", get_config, SERVICE_SCHEMA),
        ("list_codes", list_codes, SERVICE_SCHEMA),
        ("read_code", read_code, REMOVE_SCHEMA),
        ("add_code", add_code, ADD_SCHEMA),
        ("remove_code", remove_code, REMOVE_SCHEMA),
        ("refresh", refresh, vol.Schema({})),
    ):
        hass.services.async_register(
            DOMAIN,
            name,
            partial(handler, hass),
            schema=schema,
            supports_response=SupportsResponse.OPTIONAL,
        )

    _LOGGER.info(
        "homekit_access_codes ready: discover, get_config, list_codes, read_code, "
        "add_code, remove_code, refresh"
    )
    return True


@callback
def _async_reconcile_subentries(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: AccessCodeCoordinator
) -> None:
    """Give every code on the lock a subentry.

    The lock is the source of truth. Codes added from Apple Home or the keypad,
    or present before this integration was set up, are adopted with a generic
    name the user can rename. Subentries whose identifier is no longer on the
    lock are deliberately left alone -- deleting someone's labels because a read
    came back short would be far worse than showing a stale one.
    """
    if not coordinator.last_update_success or not coordinator.data:
        return

    known = {
        subentry.data.get("identifier") for subentry in entry.subentries.values()
    }
    hkid = entry.data[CONF_HKID]

    for identifier in coordinator.data.get("identifiers", []):
        if identifier in known or coordinator.suppress_adoption:
            # A flow is mid-add; leave the new identifier for it to name.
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
        except Exception as err:  # noqa: BLE001 - never let one bad slot stop the rest
            _LOGGER.debug("Could not adopt access code %s: %s", identifier, err)
        else:
            _LOGGER.info(
                "Adopted access code %s on %s; rename it from the integration page",
                identifier,
                coordinator.device_name,
            )

    orphaned = sorted(
        identifier
        for identifier in known
        if identifier is not None
        and identifier not in coordinator.data.get("identifiers", [])
    )
    if orphaned:
        # Deliberately outside the suppress_adoption guard: if the lock drops a
        # code by itself, this is the only thing that reports it, and it is
        # most likely to happen right after an add.
        _LOGGER.warning(
            "%s no longer reports access code(s) %s, but entries for them remain. "
            "Home Assistant did not delete these - the lock dropped them, or another "
            "controller removed them",
            coordinator.device_name,
            ", ".join(str(i) for i in orphaned),
        )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one lock. Each lock gets its own config entry."""
    hkid = entry.data[CONF_HKID]
    store: dict[str, AccessCodeCoordinator] = hass.data.setdefault(DOMAIN, {}).setdefault(
        DATA_COORDINATORS, {}
    )

    seconds = entry.options.get(CONF_SCAN_INTERVAL, entry.data.get(CONF_SCAN_INTERVAL, 0))
    scan_interval = timedelta(seconds=seconds) if seconds else None

    row = next(
        (r for r in _inventory(hass) if r["key"] == hkid and r["supports_access_codes"]),
        None,
    )
    if row is None:
        # homekit_controller may still be connecting; HA retries.
        raise ConfigEntryNotReady(f"Lock {hkid} is not available yet")

    coordinator = AccessCodeCoordinator(
        hass, hkid, row["device"], row["iids"], row["name"], scan_interval, entry
    )
    store[hkid] = coordinator

    # A first read can fail for reasons a retry will not fix (a sleeping lock).
    # Let the entry load and show that on the entity instead of blocking setup.
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady as err:
        _LOGGER.warning(
            "Initial access code read failed for %s: %s. The entry will still load; "
            "press Refresh access codes once the lock is reachable",
            coordinator.device_name,
            err,
        )

    _async_remove_stray_lock_subentry(hass, entry)

    # adopt whatever is already on the lock, then keep doing so on every read
    _async_reconcile_subentries(hass, entry, coordinator)
    entry.async_on_unload(
        coordinator.async_add_listener(
            lambda: _async_reconcile_subentries(hass, entry, coordinator)
        )
    )

    _snapshot_subentries(hass, entry)
    _LOGGER.info("Tracking access codes on %s", coordinator.device_name)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    return True


@callback
def _async_remove_stray_lock_subentry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clean up the "lock" subentry an earlier version created.

    That version filed the lock's own entities under a subentry purely to avoid
    the "Devices that don't belong to a sub-entry" heading. It was reverted, so
    remove any left behind rather than leaving an empty group in the UI. Safe to
    delete this function once no installs carry one.
    """
    for subentry_id, subentry in list(entry.subentries.items()):
        if subentry.subentry_type != SUBENTRY_LOCK:
            continue
        try:
            hass.config_entries.async_remove_subentry(entry, subentry_id)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not remove the stray lock subentry: %s", err)
        else:
            _LOGGER.info("Removed the leftover lock grouping from %s", entry.title)


@callback
def _snapshot_subentries(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, tuple[str, int | None]]:
    """Remember which lock and identifier each subentry holds.

    Removing a subentry gives the integration no callback, so removals are
    detected by diffing against this snapshot when the update listener fires.
    The pairing id is recorded alongside the identifier so a removal can never
    be applied to a different lock than the one it came from -- identifiers are
    only unique per lock, so an identifier alone is not safe to act on.
    """
    hkid = entry.data[CONF_HKID]
    snapshot = {
        subentry_id: (hkid, subentry.data.get("identifier"))
        for subentry_id, subentry in entry.subentries.items()
    }
    hass.data.setdefault(DOMAIN, {}).setdefault(DATA_SUBENTRIES, {})[entry.entry_id] = snapshot
    return snapshot


async def _async_entry_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """React to subentry removals and option changes."""
    store = hass.data.get(DOMAIN, {}).get(DATA_COORDINATORS, {})
    coordinator = store.get(entry.data[CONF_HKID])
    if coordinator is None:
        return

    hkid = entry.data[CONF_HKID]
    previous = hass.data.get(DOMAIN, {}).get(DATA_SUBENTRIES, {}).get(entry.entry_id, {})
    current = _snapshot_subentries(hass, entry)

    removed = []
    for subentry_id, snapshot in previous.items():
        if subentry_id in current:
            continue
        snapshot_hkid, identifier = snapshot
        if identifier is None:
            continue
        if snapshot_hkid != hkid:
            # Belongs to a different lock; identifiers are only unique per lock,
            # so acting on it here would delete the wrong code.
            _LOGGER.error(
                "Refusing to delete access code %s from %s: the removed entry belongs "
                "to lock %s. Please report this with the surrounding log",
                identifier,
                coordinator.device_name,
                snapshot_hkid,
            )
            continue
        removed.append(identifier)

    if removed:
        _LOGGER.info(
            "Subentries removed from %s: %s. Previous=%s current=%s -> deleting codes %s",
            entry.title,
            sorted(set(previous) - set(current)),
            {k[-6:]: v for k, v in previous.items()},
            {k[-6:]: v for k, v in current.items()},
            removed,
        )

    for identifier in removed:
        try:
            await async_remove_code(hass, coordinator.device, coordinator.iids, identifier)
        except HomeAssistantError as err:
            # The code may already be gone from the lock; the subentry is still
            # removed either way, so log rather than resurrect it.
            _LOGGER.warning(
                "Removed the entry for access code %s but could not delete it from %s: %s",
                identifier,
                coordinator.device_name,
                err,
            )

    seconds = entry.options.get(CONF_SCAN_INTERVAL, entry.data.get(CONF_SCAN_INTERVAL, 0))
    wanted = timedelta(seconds=seconds) if seconds else None
    if wanted != coordinator.update_interval:
        await hass.config_entries.async_reload(entry.entry_id)
    elif removed:
        await coordinator.async_refresh()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data.get(DOMAIN, {}).get(DATA_COORDINATORS, {}).pop(entry.data[CONF_HKID], None)
        hass.data.get(DOMAIN, {}).get(DATA_SUBENTRIES, {}).pop(entry.entry_id, None)
    return unloaded
