"""Talk to a HomeKit lock's Access Code service through homekit_controller.

Everything that touches homekit_controller or aiohomekit internals lives in
this module, so a change in either one means fixing one file.

Control point operations use HAP "write with response": the controller writes
a request to the Access Code Control Point and the reply arrives in the
response to that same write. aiohomekit has no public API for that, so the
CoAP (Thread) and BLE transports are each driven directly below. Reads use the
public get_characteristics API.

Private aiohomekit names used here, checked against aiohomekit 4.0.1:
    CoAPPairing._ensure_connected, CoAPPairing.connection.enc_ctx.post_all
    BlePairing._operation_lock, ._populate_accessories_and_characteristics,
    ._async_request, ._restore_pending, ._async_restore_subscriptions, ._shutdown
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
import logging
import traceback
from typing import TYPE_CHECKING, Any

from aiocoap.error import Error as CoAPError
from aiohomekit.exceptions import HomeKitException
from aiohomekit.model.characteristics import CharacteristicsTypes
from aiohomekit.model.services import ServicesTypes
from aiohomekit.protocol.tlv import HAP_TLV
from aiohomekit.uuid import normalize_uuid
from bleak.exc import BleakError
from homeassistant.components.homekit_controller.const import KNOWN_DEVICES
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

from . import access_code as ac
from .const import HOMEKIT_DOMAIN, MAX_LENGTH_QUIRKS

if TYPE_CHECKING:
    from homeassistant.components.homekit_controller.connection import HKDevice

_LOGGER = logging.getLogger(__name__)

_SERVICE_ACCESS_CODE = normalize_uuid(ServicesTypes.ACCESS_CODE)
_CHAR_SUPPORTED_CONFIGURATION = normalize_uuid(CharacteristicsTypes.ACCESS_CODE_SUPPORTED_CONFIGURATION)
_CHAR_CONTROL_POINT = normalize_uuid(CharacteristicsTypes.ACCESS_CODE_CONTROL_POINT)
_CHAR_CONFIGURATION_STATE = normalize_uuid(CharacteristicsTypes.CONFIGURATION_STATE)


class LockRefusedError(HomeAssistantError):
    """The lock answered and said no, so trying again will not help."""


class CodeNotFoundError(LockRefusedError):
    """The lock has no code with that identifier."""


@dataclass(frozen=True)
class AccessCodeIids:
    """Where the Access Code service lives on an accessory."""

    aid: int
    control_iid: int
    config_iid: int | None = None
    state_iid: int | None = None

    def as_dict(self) -> dict[str, int | None]:
        return {
            "aid": self.aid,
            "control_iid": self.control_iid,
            "config_iid": self.config_iid,
            "state_iid": self.state_iid,
        }


@dataclass
class LockCandidate:
    """A homekit_controller device and whether it supports access codes."""

    hkid: str
    name: str
    transport: str
    iids: AccessCodeIids | None
    error: str | None = None

    @property
    def supports_access_codes(self) -> bool:
        return self.iids is not None


# --------------------------------------------------------------------------
# Finding locks
# --------------------------------------------------------------------------


def _known_devices(hass: HomeAssistant) -> dict[str, HKDevice]:
    """homekit_controller's live connections, keyed by pairing id."""
    return dict(hass.data.get(KNOWN_DEVICES) or {})


def _transport(device: HKDevice) -> str:
    return str(getattr(getattr(device.pairing, "transport", None), "value", "?"))


def device_name(device: HKDevice) -> str:
    """Best available human name for a homekit_controller device."""
    try:
        for accessory in device.pairing.accessories:
            if name := getattr(accessory, "name", None):
                return str(name)
    except Exception:
        pass
    if (entry := getattr(device, "config_entry", None)) is not None and entry.title:
        return str(entry.title)
    return str(device.unique_id)


def find_access_code_iids(device: HKDevice) -> AccessCodeIids | None:
    """Locate the Access Code service (0x260) on a device, if it has one."""
    for accessory in device.pairing.accessories:
        for service in accessory.services:
            if normalize_uuid(service.type) != _SERVICE_ACCESS_CODE:
                continue
            found: dict[str, int] = {}
            for char in service.characteristics:
                char_type = normalize_uuid(char.type)
                if char_type == _CHAR_CONTROL_POINT:
                    found["control_iid"] = char.iid
                elif char_type == _CHAR_SUPPORTED_CONFIGURATION:
                    found["config_iid"] = char.iid
                elif char_type == _CHAR_CONFIGURATION_STATE:
                    found["state_iid"] = char.iid
            if "control_iid" in found:
                return AccessCodeIids(aid=accessory.aid, **found)
    return None


def inventory(hass: HomeAssistant) -> list[LockCandidate]:
    """Every homekit_controller device, and whether it supports access codes."""
    rows: list[LockCandidate] = []
    for hkid, device in _known_devices(hass).items():
        iids: AccessCodeIids | None = None
        error: str | None = None
        try:
            iids = find_access_code_iids(device)
        except Exception as err:
            error = str(err)
        rows.append(LockCandidate(str(hkid), device_name(device), _transport(device), iids, error))
    return rows


def _describe(rows: list[LockCandidate]) -> str:
    return (
        ", ".join(f"{r.name}{' [access codes]' if r.supports_access_codes else ''}" for r in rows) or "none"
    )


def _hkid_for_device_id(hass: HomeAssistant, device_id: str) -> str | None:
    """Map a device registry id to its homekit_controller pairing id."""
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        return None
    entry = hass.config_entries.async_get_entry(device.config_entry_id)
    if entry is None or entry.domain != HOMEKIT_DOMAIN:
        return None
    return entry.data.get("AccessoryPairingID")


def select_lock(hass: HomeAssistant, wanted: str | None) -> AccessCodeClient:
    """Pick the lock a service call is aimed at.

    `wanted` is a device id (from the device selector) or part of a device
    name. With nothing given, use the only device that supports access codes.
    """
    rows = inventory(hass)
    if not rows:
        raise HomeAssistantError(
            "No homekit_controller devices found. Is the HomeKit Device integration loaded?"
        )

    if wanted:
        hkid = _hkid_for_device_id(hass, wanted)
        if hkid is not None:
            matches = [r for r in rows if r.hkid == hkid]
        else:
            needle = wanted.lower()
            matches = [r for r in rows if needle in r.name.lower() or needle in r.hkid.lower()]
        if not matches:
            raise HomeAssistantError(
                f"No HomeKit device matching {wanted!r}. Known devices: {_describe(rows)}"
            )
        if len(matches) > 1:
            raise HomeAssistantError(
                f"{wanted!r} matched several devices: {_describe(matches)}. Be more specific."
            )
        row = matches[0]
        if not row.supports_access_codes:
            capable = [r for r in rows if r.supports_access_codes]
            raise HomeAssistantError(
                f"{row.name} does not expose a HomeKit Access Code service (0x260). "
                f"Devices that do: {_describe(capable)}"
            )
        return AccessCodeClient(hass, row.hkid)

    capable = [r for r in rows if r.supports_access_codes]
    if not capable:
        raise HomeAssistantError(
            "None of your HomeKit devices expose an Access Code service (0x260). "
            f"Seen: {_describe(rows)}. Run homekit_access_codes.discover for detail."
        )
    if len(capable) > 1:
        raise HomeAssistantError(
            f"Several devices support access codes: {_describe(capable)}. Pass the 'device' field to choose one."
        )
    return AccessCodeClient(hass, capable[0].hkid)


@contextmanager
def _lock_errors(pairing: Any = None) -> Iterator[None]:
    """Report an unreachable lock or an unreadable reply as HomeAssistantError.

    BleakError is here because the Bluetooth path below skips the aiohomekit
    wrappers that would otherwise translate it. aiocoap errors other than
    network errors pass through aiohomekit as they are.

    Pass the pairing when talking to the lock. When a request over Thread times
    out, aiohomekit drops the connection by setting it to None, and requests
    that were waiting their turn on it fail with AttributeError. That is common
    when a lock goes away, because homekit_controller polls it every minute.
    """
    try:
        yield
    except (HomeKitException, BleakError, CoAPError) as err:
        raise HomeAssistantError(f"Could not reach the lock: {type(err).__name__}: {err}") from err
    except AttributeError as err:
        if pairing is None or pairing.is_connected:
            raise
        raise HomeAssistantError("Could not reach the lock: the connection was lost") from err
    except TimeoutError as err:
        raise HomeAssistantError("Timed out talking to the lock") from err
    except ac.MalformedReplyError as err:
        raise HomeAssistantError(f"The lock sent a reply that could not be read: {err}") from err


# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------


def redact(payload: bytes) -> str:
    """Hex for logging, with any embedded access code masked.

    Debug logs persist on disk, so a door code must never appear in one.
    """
    try:
        out = []
        for type_, raw in ac.decode_tlv(payload):
            if type_ in (ac.T_REQUEST, ac.T_RESPONSE):
                inner = []
                for sub_t, sub in ac.decode_tlv(raw):
                    inner.append(
                        f"{sub_t:02x}=<{len(sub)} digits redacted>"
                        if sub_t == ac.T_ACCESS_CODE
                        else f"{sub_t:02x}={sub.hex()}"
                    )
                out.append(f"{type_:02x}=[{' '.join(inner)}]")
            else:
                out.append(f"{type_:02x}={raw.hex()}")
        return " ".join(out)
    except Exception:
        return f"<{len(payload)} bytes>"


# --------------------------------------------------------------------------
# The client
# --------------------------------------------------------------------------


class AccessCodeClient:
    """Access code operations on one lock.

    Holds the pairing id rather than the homekit_controller device object, and
    looks the device up on every call, so it keeps working when
    homekit_controller reloads and replaces that object.
    """

    def __init__(self, hass: HomeAssistant, hkid: str) -> None:
        self.hass = hass
        self.hkid = hkid
        self._iids_for: tuple[int, AccessCodeIids] | None = None

    @property
    def device(self) -> HKDevice:
        device = _known_devices(self.hass).get(self.hkid)
        if device is None:
            raise HomeAssistantError(f"HomeKit device {self.hkid} is not loaded")
        return device

    @property
    def available(self) -> bool:
        return self.hkid in _known_devices(self.hass)

    @property
    def name(self) -> str:
        return device_name(self.device)

    @property
    def transport(self) -> str:
        return _transport(self.device)

    @property
    def iids(self) -> AccessCodeIids:
        device = self.device
        if self._iids_for is None or self._iids_for[0] != id(device):
            iids = find_access_code_iids(device)
            if iids is None:
                raise HomeAssistantError(f"{self.name} does not expose a HomeKit Access Code service (0x260)")
            self._iids_for = (id(device), iids)
        return self._iids_for[1]

    def accessory(self) -> Any:
        """The aiohomekit Accessory for this lock, for name/manufacturer/model."""
        try:
            return self.device.pairing.accessories.aid(self.iids.aid)
        except Exception:
            return None

    # ---- reads -----------------------------------------------------------

    async def read_configuration(self) -> ac.SupportedConfiguration:
        """The lock's code limits, trimmed by any known firmware quirks."""
        iids = self.iids
        if iids.config_iid is None:
            raise HomeAssistantError("This lock has no Access Code Supported Configuration characteristic")
        pairing = self.device.pairing
        with _lock_errors(pairing):
            results = await pairing.get_characteristics([(iids.aid, iids.config_iid)])
        entry = results.get((iids.aid, iids.config_iid), {})
        if "value" not in entry:
            raise HomeAssistantError(f"Could not read supported configuration: {entry}")
        raw = entry["value"]
        with _lock_errors():
            cfg = ac.decode_supported_configuration(
                bytes.fromhex(raw) if isinstance(raw, str) else bytes(raw)
            )
        return self._apply_quirks(cfg)

    def _apply_quirks(self, cfg: ac.SupportedConfiguration) -> ac.SupportedConfiguration:
        accessory = self.accessory()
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

    async def configuration_state(self) -> int | None:
        """The Configuration State counter, which the lock bumps on change."""
        iids = self.iids
        if iids.state_iid is None:
            return None
        try:
            res = await self.device.pairing.get_characteristics([(iids.aid, iids.state_iid)])
        except Exception as err:
            _LOGGER.debug("Could not read configuration state: %s", err)
            return None
        return res.get((iids.aid, iids.state_iid), {}).get("value")

    # ---- control point operations -----------------------------------------

    async def list_codes(self) -> tuple[ac.Operation | None, list[ac.AccessCode]]:
        """The codes on the lock. Many locks report identifiers only."""
        response = await self._write_with_response(ac.encode_list_request())
        operation, codes = _decode(response)
        if not codes and operation is not ac.Operation.LIST:
            # Not the same as a lock with no codes, which still echoes LIST.
            raise HomeAssistantError(
                f"The lock's reply to a list request was not a code list ({redact(response) or 'empty'})"
            )
        for code in codes:
            # A failure is reported as an entry with a status and no identifier.
            # "Does not exist" there just means the lock is empty.
            if code.identifier is None and not code.ok and code.status is not ac.StatusCode.DOES_NOT_EXIST:
                raise HomeAssistantError(f"The lock could not list its codes: {code.status_text}")
        return operation, [code for code in codes if code.identifier is not None]

    async def read_code(self, identifier: int) -> tuple[ac.AccessCode, int]:
        """Read one code. Returns the entry and the identifier width that worked."""
        return await self._run_by_identifier(ac.encode_read_request_one, identifier)

    async def add_code(self, code: str) -> ac.AccessCode:
        """Program a code after checking it against the lock's limits."""
        cfg = await self.read_configuration()
        try:
            cfg.validate(code)
        except ac.AccessCodeError as err:
            raise LockRefusedError(
                f"{err.status.description} (lock accepts {cfg.min_length}-{cfg.max_length} digits)"
            ) from err

        response = await self._write_with_response(ac.encode_add_request(code))
        operation, codes = _decode(response)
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
            raise LockRefusedError(f"Lock refused the {operation.name}: {entry.status_text}")
        if entry.identifier is None:
            raise HomeAssistantError("The lock accepted the code but did not say which identifier it got")
        _LOGGER.info("Added access code to %s, assigned identifier %d", self.name, entry.identifier)
        return entry

    async def remove_code(self, identifier: int) -> ac.AccessCode:
        """Delete a code by identifier."""
        # Deletions are the one destructive thing this integration does, so
        # record who asked for them when debug logging is on.
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "Deleting access code %s from %s. Called from:\n%s",
                identifier,
                self.name,
                "".join(traceback.format_stack(limit=8)[:-1]).rstrip(),
            )
        entry, _width = await self._run_by_identifier(ac.encode_remove_request, identifier)
        _LOGGER.info("Removed access code identifier %d from %s", identifier, self.name)
        return entry

    async def _run_by_identifier(self, encoder: Any, identifier: int) -> tuple[ac.AccessCode, int]:
        """Run an identifier-based operation, retrying with a narrower encoding.

        The MK1 reports identifiers as 4-byte little-endian, so that is tried
        first. Other firmware uses a single byte; if the lock says the code does
        not exist, retry narrow before believing it.
        """
        widths = (4, 1) if identifier <= 0xFF else (4,)
        for width in widths:
            response = await self._write_with_response(encoder(identifier, width))
            operation, codes = _decode(response)
            if operation is None or not codes:
                raise HomeAssistantError(
                    f"Lock returned no usable result ({len(response)} bytes, {width}-byte identifier)."
                )
            entry = codes[0]
            if entry.status != ac.StatusCode.DOES_NOT_EXIST:
                if not entry.ok:
                    raise LockRefusedError(f"Lock refused the {operation.name}: {entry.status_text}")
                if entry.identifier is None:
                    entry = replace(entry, identifier=identifier)
                return entry, width
            _LOGGER.debug("Identifier %d not found with %d-byte encoding", identifier, width)
        raise CodeNotFoundError(
            f"Lock reports no access code with identifier {identifier}. "
            "Run list_codes to see the identifiers it knows about."
        )

    # ---- transports --------------------------------------------------------

    async def _write_with_response(self, payload: bytes) -> bytes:
        """Write to the control point and return the accessory's response body."""
        pairing = self.device.pairing
        iids = self.iids
        transport = self.transport
        request = ac.tlv(HAP_TLV.kTLVHAPParamParamReturnResponse, b"\x01") + ac.tlv(
            HAP_TLV.kTLVHAPParamValue, payload
        )
        _LOGGER.debug(
            "Control point write to iid %d over %s: %s", iids.control_iid, transport, redact(payload)
        )

        if transport == "coap":
            with _lock_errors(pairing):
                raw = await _write_with_response_coap(pairing, iids.control_iid, request)
        elif transport == "ble":
            with _lock_errors(pairing):
                raw = await _write_with_response_ble(pairing, iids.aid, iids.control_iid, request)
        else:
            raise HomeAssistantError(
                f"Access codes are not supported over the {transport!r} transport (only Thread and Bluetooth)."
            )
        with _lock_errors():
            return _extract_response_value(raw)


def _decode(response: bytes) -> tuple[ac.Operation | None, list[ac.AccessCode]]:
    with _lock_errors():
        return ac.decode_response(response)


def _extract_response_value(raw: bytes) -> bytes:
    if not raw:
        raise HomeAssistantError(
            "The lock accepted the write but returned an empty body. That usually means "
            "the return-response flag was not honoured."
        )
    return dict(ac.decode_tlv(raw)).get(HAP_TLV.kTLVHAPParamValue, b"")


async def _write_with_response_coap(pairing: Any, iid: int, request: bytes) -> bytes:
    """Thread/CoAP: post_all already surfaces the response body."""
    from aiohomekit.controller.coap.pdu import OpCode, PDUStatus

    await pairing._ensure_connected()
    enc_ctx = pairing.connection.enc_ctx
    if enc_ctx is None:
        raise HomeAssistantError("The lock is not connected")
    result = (await enc_ctx.post_all(OpCode.CHAR_WRITE, [iid], [request]))[0]
    if isinstance(result, PDUStatus):
        raise HomeAssistantError(f"Lock rejected the control point write: {result.description}")
    return bytes(result or b"")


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
            char = pairing.accessories.aid(aid).characteristics.iid(iid)
            if char is None:
                raise HomeAssistantError(f"Characteristic iid {iid} not found on accessory {aid}")
            raw = await pairing._async_request(OpCode.CHAR_WRITE, char, request)
        finally:
            if not getattr(pairing, "_shutdown", False) and getattr(pairing, "_restore_pending", False):
                await pairing._async_restore_subscriptions()

    return bytes(raw or b"")
