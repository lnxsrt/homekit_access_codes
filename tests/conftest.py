"""Fixtures: a fake homekit_controller device backed by a fake lock."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Generator
from types import SimpleNamespace
from typing import Any

from aiohomekit.model import Accessories
from aiohomekit.protocol.tlv import HAP_TLV
from homeassistant.components.homekit_controller.const import IDENTIFIER_ACCESSORY_ID, KNOWN_DEVICES
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.homekit_access_codes import access_code as ac
from custom_components.homekit_access_codes.const import CONF_HKID, DOMAIN

HKID = "AA:BB:CC:DD:EE:FF"
AID = 1
CONFIG_IID = 16387
CONTROL_IID = 16388
STATE_IID = 16389


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> Generator[None]:
    yield


def accessories(name: str = "Front Door", model: str = "MK1", access_codes: bool = True) -> Accessories:
    services: list[dict[str, Any]] = [
        {
            "iid": 1,
            "type": "3E",
            "characteristics": [
                {"iid": 2, "type": "23", "perms": ["pr"], "format": "string", "value": name},
                {
                    "iid": 3,
                    "type": "20",
                    "perms": ["pr"],
                    "format": "string",
                    "value": "Sleekpoint Innovations",
                },
                {"iid": 4, "type": "21", "perms": ["pr"], "format": "string", "value": model},
                {"iid": 5, "type": "30", "perms": ["pr"], "format": "string", "value": "SN123"},
                {"iid": 6, "type": "52", "perms": ["pr"], "format": "string", "value": "0.13.76"},
                {"iid": 7, "type": "14", "perms": ["pw"], "format": "bool"},
            ],
        }
    ]
    if access_codes:
        services.append(
            {
                "iid": 16384,
                "type": "260",
                "characteristics": [
                    {"iid": CONFIG_IID, "type": "261", "perms": ["pr"], "format": "tlv8"},
                    {"iid": CONTROL_IID, "type": "262", "perms": ["pr", "pw"], "format": "tlv8"},
                    {"iid": STATE_IID, "type": "263", "perms": ["pr", "ev"], "format": "uint16"},
                ],
            }
        )
    return Accessories.from_list([{"aid": AID, "services": services}])


class FakeLock:
    """Speaks the Access Code control point protocol like a ThorBolt MK1.

    LIST returns identifiers only (no code, no status), identifiers are 4-byte
    little-endian, and the lock advertises 4-8 digits and 50 codes.
    """

    def __init__(self) -> None:
        self.codes: dict[int, str] = {}
        self.state = 0
        self.reuse_identifiers = False
        self.refuse_removals = False
        self.requests: list[tuple[int, bytes]] = []

    def supported_configuration(self) -> bytes:
        return (
            ac.tlv(1, b"\x01")
            + ac.tlv(2, b"\x04")
            + ac.tlv(3, b"\x08")
            + ac.tlv(4, (50).to_bytes(2, "little"))
        )

    def handle(self, payload: bytes) -> bytes:
        fields = ac.decode_tlv(payload)
        op = ac.Operation(fields[0][1][0])
        self.requests.append((op, payload))
        requests = [dict(ac.decode_tlv(v)) for t, v in fields if t == ac.T_REQUEST]

        def ident(i: int) -> bytes:
            return ac.tlv(ac.T_IDENTIFIER, i.to_bytes(4, "little"))

        def status(s: ac.StatusCode) -> bytes:
            return ac.tlv(ac.T_STATUS, bytes([s]))

        entries: list[bytes] = []
        if op == ac.Operation.LIST:
            entries = [ident(i) for i in sorted(self.codes)]
        elif op == ac.Operation.ADD:
            code = bytes(requests[0][ac.T_ACCESS_CODE]).decode()
            if code in self.codes.values():
                entries = [status(ac.StatusCode.DUPLICATE_CODE)]
            else:
                new_id = max(self.codes, default=0) + 1
                if self.reuse_identifiers:
                    new_id = next(i for i in range(1, 100) if i not in self.codes)
                self.codes[new_id] = code
                self.state += 1
                entries = [ident(new_id) + status(ac.StatusCode.SUCCESS)]
        elif op in (ac.Operation.READ, ac.Operation.REMOVE):
            raw = bytes(requests[0][ac.T_IDENTIFIER])
            identifier = int.from_bytes(raw, "little")
            if len(raw) != 4 or identifier not in self.codes:
                entries = [ac.tlv(ac.T_IDENTIFIER, raw) + status(ac.StatusCode.DOES_NOT_EXIST)]
            elif op == ac.Operation.READ:
                entries = [
                    ident(identifier)
                    + ac.tlv(ac.T_ACCESS_CODE, self.codes[identifier].encode())
                    + status(ac.StatusCode.SUCCESS)
                ]
            elif self.refuse_removals:
                entries = [ident(identifier) + status(ac.StatusCode.INVALID_REQUEST)]
            else:
                del self.codes[identifier]
                self.state += 1
                entries = [ident(identifier) + status(ac.StatusCode.SUCCESS)]

        body = ac.tlv(ac.T_OPERATION, bytes([op])) + ac.SEPARATOR.join(
            ac.tlv(ac.T_RESPONSE, e) for e in entries
        )
        return body


def answer(lock: FakeLock, body: bytes) -> bytes:
    request = dict(ac.decode_tlv(body))
    assert request[HAP_TLV.kTLVHAPParamParamReturnResponse] == b"\x01"
    return ac.tlv(HAP_TLV.kTLVHAPParamValue, lock.handle(request[HAP_TLV.kTLVHAPParamValue]))


class FakeEncryptionContext:
    def __init__(self, lock: FakeLock) -> None:
        self.lock = lock

    async def post_all(self, opcode: Any, iids: list[int], data: list[bytes]) -> list[bytes]:
        assert iids == [CONTROL_IID]
        return [answer(self.lock, data[0])]


class FakeCoAPPairing:
    def __init__(self, lock: FakeLock, accs: Accessories) -> None:
        self.lock = lock
        self.accessories = accs
        self.transport = SimpleNamespace(value="coap")
        self.connection = SimpleNamespace(enc_ctx=FakeEncryptionContext(lock))
        self.error: Exception | None = None
        self.is_connected = True
        self.attempts = 0
        self.connection_dropped = False
        self.availability_listeners: set[Callable[[bool], None]] = set()

    def dispatcher_availability_changed(self, callback: Callable[[bool], None]) -> Callable[[], None]:
        self.availability_listeners.add(callback)
        return lambda: self.availability_listeners.discard(callback)

    def reconnected(self) -> None:
        for callback in self.availability_listeners:
            callback(True)

    async def _ensure_connected(self) -> None:
        self.attempts += 1
        if self.connection_dropped and not self.error:
            self.connection_dropped = False
            self.reconnected()
        await asyncio.sleep(0)
        if self.error:
            raise self.error

    async def get_characteristics(self, chars: Any) -> dict[tuple[int, int], dict[str, Any]]:
        out = {}
        for aid, iid in chars:
            if iid == CONFIG_IID:
                out[(aid, iid)] = {"value": self.lock.supported_configuration()}
            elif iid == STATE_IID:
                out[(aid, iid)] = {"value": self.lock.state}
        return out


class FakeBlePairing(FakeCoAPPairing):
    """The parts of aiohomekit's BlePairing the Bluetooth path uses."""

    def __init__(self, lock: FakeLock, accs: Accessories) -> None:
        super().__init__(lock, accs)
        self.transport = SimpleNamespace(value="ble")
        self.connection = None
        self._operation_lock = asyncio.Lock()
        self._shutdown = False
        self._restore_pending = False
        self.restored = 0

    async def _populate_accessories_and_characteristics(self) -> None:
        assert self._operation_lock.locked()
        self._restore_pending = True

    async def _async_request(self, opcode: Any, char: Any, data: bytes) -> bytes:
        assert self._operation_lock.locked()
        assert char.iid == CONTROL_IID
        if self.error:
            raise self.error
        return answer(self.lock, data)

    async def _async_restore_subscriptions(self) -> None:
        self._restore_pending = False
        self.restored += 1


@pytest.fixture
def fake_lock() -> FakeLock:
    return FakeLock()


@pytest.fixture
def homekit_device(hass: HomeAssistant, fake_lock: FakeLock) -> SimpleNamespace:
    """A loaded homekit_controller device for the lock, with its registry entries."""
    # Pretend homekit_controller is set up so it is not loaded for real.
    hass.config.components.add("homekit_controller")
    hk_entry = MockConfigEntry(
        domain="homekit_controller", data={"AccessoryPairingID": HKID}, title="Front Door"
    )
    hk_entry.add_to_hass(hass)
    device_entry = dr.async_get(hass).async_get_or_create(
        config_entry_id=hk_entry.entry_id,
        identifiers={(IDENTIFIER_ACCESSORY_ID, f"{HKID}:aid:{AID}")},
        name="Front Door",
    )
    device = SimpleNamespace(
        unique_id=HKID,
        pairing=FakeCoAPPairing(fake_lock, accessories()),
        config_entry=hk_entry,
        registry_id=device_entry.id,
    )
    hass.data.setdefault(KNOWN_DEVICES, {})[HKID] = device
    return device


@pytest.fixture
def config_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Front Door",
        unique_id=HKID,
        data={CONF_HKID: HKID, CONF_SCAN_INTERVAL: 0},
        version=2,
        minor_version=1,
    )
    entry.add_to_hass(hass)
    return entry
