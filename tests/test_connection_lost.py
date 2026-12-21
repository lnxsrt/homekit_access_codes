"""An unreachable lock, through aiohomekit's real Thread connection classes.

Only the network is faked. The other tests replace the whole pairing, which
hides how aiohomekit really fails.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
import struct
from types import SimpleNamespace

from aiocoap import Code
from aiohomekit.controller.coap.connection import CoAPHomeKitConnection, EncryptionContext
from aiohomekit.controller.coap.pairing import CoAPPairing
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.homekit_access_codes.const import CONF_CODE, CONF_LABEL, DOMAIN, SUBENTRY_CODE

from .conftest import CONTROL_IID, FakeLock, answer


class NoCipher:
    def encrypt(self, nonce: bytes, data: bytes, aad: bytes) -> bytes:
        return data

    decrypt = encrypt


class LockNetwork:
    """Answers control point writes like the lock does, in CoAP PDUs."""

    def __init__(self, lock: FakeLock) -> None:
        self.lock = lock

    def request(self, message) -> SimpleNamespace:
        _control, _opcode, tid, iid, length = struct.unpack("<BBBHH", message.payload[:7])
        assert iid == CONTROL_IID
        body = answer(self.lock, message.payload[7 : 7 + length])
        reply = asyncio.get_running_loop().create_future()
        reply.set_result(
            SimpleNamespace(code=Code.CHANGED, payload=struct.pack("<BBBH", 2, tid, 0, len(body)) + body)
        )
        return SimpleNamespace(response=reply)

    async def shutdown(self) -> None:
        pass


class SilentNetwork:
    """Requests go out and nothing ever comes back."""

    def request(self, message) -> SimpleNamespace:
        return SimpleNamespace(response=asyncio.Event().wait())

    async def shutdown(self) -> None:
        pass


@pytest.fixture
def take_lock_away(homekit_device, monkeypatch: pytest.MonkeyPatch) -> Callable[[], CoAPPairing]:
    """Swap in a real pairing that believes it is connected to a lock that is gone."""

    async def verify(self, pairing_data) -> None:
        raise TimeoutError

    # aiohomekit waits 16 seconds for a reply
    monkeypatch.setattr(EncryptionContext.post_bytes, "__defaults__", (0.1,))
    monkeypatch.setattr(CoAPHomeKitConnection, "do_pair_verify", verify)

    def _take_away() -> CoAPPairing:
        connection = object.__new__(CoAPHomeKitConnection)
        connection.address = "[::1]:5683"
        connection.connection_lock = asyncio.Lock()
        cipher = NoCipher()
        connection.enc_ctx = EncryptionContext(cipher, cipher, cipher, "coap://[::1]/", SilentNetwork())
        pairing = object.__new__(CoAPPairing)
        pairing.connection = connection
        pairing.connection_future = None
        pairing.connection_lock = asyncio.Condition()
        pairing.pairing_data = {}
        pairing.subscriptions = set()
        pairing.availability_listeners = set()
        pairing._shutdown = False
        pairing._accessories_state = SimpleNamespace(accessories=homekit_device.pairing.accessories)
        homekit_device.pairing = pairing
        return pairing

    return _take_away


async def _poll(pairing: CoAPPairing) -> asyncio.Task:
    """homekit_controller's own request, sent just before ours."""
    task = asyncio.create_task(pairing.connection.enc_ctx.post_bytes(b"poll"))
    await asyncio.sleep(0.01)
    assert pairing.connection.enc_ctx.lock.locked()
    return task


@pytest.mark.parametrize("situation", ["idle", "poll waiting", "already lost", "shutting down"])
async def test_delete(
    hass: HomeAssistant,
    take_lock_away,
    config_entry: MockConfigEntry,
    fake_lock: FakeLock,
    caplog: pytest.LogCaptureFixture,
    situation: str,
) -> None:
    fake_lock.codes = {1: "1111", 2: "2222"}
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    pairing = take_lock_away()
    others = [await _poll(pairing)] if situation == "poll waiting" else []
    if situation in ("already lost", "shutting down"):
        pairing.connection.enc_ctx.coap_ctx = None
    pairing._shutdown = situation == "shutting down"

    subentry_id = next(i for i, s in config_entry.subentries.items() if s.data["identifier"] == 2)
    hass.config_entries.async_remove_subentry(config_entry, subentry_id)
    await hass.async_block_till_done()
    await asyncio.gather(*others, return_exceptions=True)

    assert ir.async_get(hass).async_get_issue(DOMAIN, f"pending_removal_{config_entry.entry_id}")
    assert config_entry.runtime_data.update_interval == timedelta(minutes=5)
    assert "Unexpected error" not in caplog.text


async def test_add(
    hass: HomeAssistant, take_lock_away, config_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    flow = hass.config_entries.subentries
    result = await flow.async_init((config_entry.entry_id, SUBENTRY_CODE), context={"source": SOURCE_USER})

    poll = await _poll(take_lock_away())
    result = await flow.async_configure(result["flow_id"], {CONF_LABEL: "Guest", CONF_CODE: "482915"})
    await asyncio.gather(poll, return_exceptions=True)
    assert result["errors"] == {"base": "cannot_connect"}


async def test_batteries_out_and_back_in(
    hass: HomeAssistant,
    homekit_device,
    take_lock_away,
    config_entry: MockConfigEntry,
    fake_lock: FakeLock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The delete goes through as soon as anything reconnects, with no time passing."""
    fake_lock.codes = {1: "1111", 2: "2222"}
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    read = homekit_device.pairing.get_characteristics
    issue = (DOMAIN, f"pending_removal_{config_entry.entry_id}")

    pairing = take_lock_away()
    subentry_id = next(i for i, s in config_entry.subentries.items() if s.data["identifier"] == 2)
    hass.config_entries.async_remove_subentry(config_entry, subentry_id)
    await hass.async_block_till_done()
    assert 2 in fake_lock.codes
    assert ir.async_get(hass).async_get_issue(*issue)

    async def verify(self, pairing_data) -> None:
        cipher = NoCipher()
        self.enc_ctx = EncryptionContext(cipher, cipher, cipher, "coap://[::1]/", LockNetwork(fake_lock))

    async def accessory_info(self) -> None:
        pass

    async def read_characteristics(self, characteristics):
        return await read(characteristics)

    monkeypatch.setattr(CoAPHomeKitConnection, "do_pair_verify", verify)
    monkeypatch.setattr(CoAPHomeKitConnection, "get_accessory_info", accessory_info)
    monkeypatch.setattr(CoAPHomeKitConnection, "read_characteristics", read_characteristics)
    # homekit_controller's next poll is what notices the lock is back
    await pairing.get_characteristics([])
    await hass.async_block_till_done(wait_background_tasks=True)

    assert fake_lock.codes == {1: "1111"}
    assert ir.async_get(hass).async_get_issue(*issue) is None
    assert config_entry.runtime_data.data.identifiers == [1]
    assert config_entry.runtime_data.update_interval is None
    assert not pairing.availability_listeners
