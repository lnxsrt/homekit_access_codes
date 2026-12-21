"""Talking to the lock: replies, errors, logging, and the Bluetooth path."""

from __future__ import annotations

import logging

from aiohomekit.exceptions import AccessoryDisconnectedError
from bleak.exc import BleakError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.homekit_access_codes import access_code as ac
from custom_components.homekit_access_codes.client import (
    AccessCodeClient,
    CodeNotFoundError,
    LockRefusedError,
)

from .conftest import HKID, FakeBlePairing, FakeLock, accessories


@pytest.fixture(params=["coap", "ble"])
def pairing(request: pytest.FixtureRequest, homekit_device, fake_lock: FakeLock):
    if request.param == "ble":
        homekit_device.pairing = FakeBlePairing(fake_lock, accessories())
    return homekit_device.pairing


async def test_add_list_read_remove(hass: HomeAssistant, pairing, fake_lock: FakeLock) -> None:
    client = AccessCodeClient(hass, HKID)
    added = await client.add_code("482915")
    assert [c.identifier for c in (await client.list_codes())[1]] == [added.identifier]
    assert (await client.read_code(added.identifier))[0].code == "482915"
    with pytest.raises(LockRefusedError, match="Duplicate"):
        await client.add_code("482915")
    await client.remove_code(added.identifier)
    assert (await client.list_codes())[1] == []
    with pytest.raises(CodeNotFoundError):
        await client.remove_code(added.identifier)


@pytest.mark.parametrize("error", [AccessoryDisconnectedError("x"), BleakError("x"), TimeoutError()])
async def test_transport_errors(hass: HomeAssistant, pairing, error: Exception) -> None:
    pairing.error = error
    with pytest.raises(HomeAssistantError) as err:
        await AccessCodeClient(hass, HKID).list_codes()
    assert not isinstance(err.value, LockRefusedError)


async def test_ble_restores_subscriptions(hass: HomeAssistant, homekit_device, fake_lock: FakeLock) -> None:
    pairing = homekit_device.pairing = FakeBlePairing(fake_lock, accessories())
    client = AccessCodeClient(hass, HKID)
    await client.list_codes()
    assert pairing.restored == 1
    pairing.error = BleakError("dropped")
    with pytest.raises(HomeAssistantError):
        await client.list_codes()
    assert pairing.restored == 2
    assert not pairing._operation_lock.locked()


@pytest.mark.parametrize(
    "reply",
    [
        b"",  # nothing
        b"\x00\x00",  # only a separator
        b"\x01\x01\x07",  # some other operation
        b"\x01\x05\x01",  # cut short
        ac.tlv(1, b"\x01") + ac.tlv(3, ac.tlv(4, b"\x01")),  # an error with no identifier
    ],
)
async def test_bad_list_reply_is_not_an_empty_lock(
    hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry, fake_lock: FakeLock, reply: bytes
) -> None:
    fake_lock.codes = {1: "1111", 2: "2222"}
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    fake_lock.handle = lambda payload: reply
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert not config_entry.runtime_data.last_update_success
    assert hass.states.get("sensor.front_door_access_codes").state == "unavailable"
    assert {s.data["identifier"] for s in config_entry.subentries.values()} == {1, 2}


@pytest.mark.parametrize("reply", [b"\x01\x01\x01", b"\x01\x01\x01" + ac.tlv(3, ac.tlv(4, b"\x09"))])
async def test_empty_lock(hass: HomeAssistant, homekit_device, fake_lock: FakeLock, reply: bytes) -> None:
    fake_lock.handle = lambda payload: reply
    assert (await AccessCodeClient(hass, HKID).list_codes())[1] == []


async def test_no_code_in_debug_logs(
    hass: HomeAssistant, homekit_device, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="aiohomekit")
    client = AccessCodeClient(hass, HKID)
    added = await client.add_code("482915")
    await client.read_code(added.identifier)
    assert "6 digits redacted" in caplog.text
    assert "482915" not in caplog.text
    assert b"482915".hex() not in caplog.text
