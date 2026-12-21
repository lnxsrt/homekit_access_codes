"""Deleting codes when things go wrong: no code may be left working unnoticed."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from aiohomekit.exceptions import AccessoryDisconnectedError
from homeassistant.components.homekit_controller.const import KNOWN_DEVICES
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.homekit_access_codes import access_code as ac
from custom_components.homekit_access_codes.const import CONF_CODE, CONF_LABEL, DOMAIN, SUBENTRY_CODE

from .conftest import STATE_IID, FakeLock

ASLEEP = AccessoryDisconnectedError("asleep")


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _names(entry: MockConfigEntry) -> dict[int, str]:
    return {s.data["identifier"]: s.title for s in entry.subentries.values()}


def _subentry(entry: MockConfigEntry, identifier: int):
    return next(s for s in entry.subentries.values() if s.data["identifier"] == identifier)


def _rename(hass: HomeAssistant, entry: MockConfigEntry, identifier: int, title: str) -> None:
    hass.config_entries.async_update_subentry(entry, _subentry(entry, identifier), title=title)


def _delete(hass: HomeAssistant, entry: MockConfigEntry, identifier: int) -> None:
    hass.config_entries.async_remove_subentry(entry, _subentry(entry, identifier).subentry_id)


def _issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"pending_removal_{entry.entry_id}")


def _removals(lock: FakeLock) -> int:
    return sum(op == ac.Operation.REMOVE for op, _ in lock.requests)


@pytest.fixture
async def entry(hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry, fake_lock: FakeLock):
    fake_lock.codes = {1: "1111", 2: "2222", 3: "3333"}
    await _setup(hass, config_entry)
    _rename(hass, config_entry, 2, "Cleaner")
    await hass.async_block_till_done()
    return config_entry


async def test_unreachable_lock_is_reported_and_retried(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    homekit_device.pairing.error = ASLEEP
    _delete(hass, entry, 2)
    await hass.async_block_till_done()
    assert 2 in fake_lock.codes
    issue = _issue(hass, entry)
    assert issue.translation_placeholders == {"lock": "Front Door", "codes": "Cleaner"}

    # polling is off, but the delete is still retried without anyone asking
    homekit_device.pairing.error = None
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert fake_lock.codes == {1: "1111", 3: "3333"}
    assert _names(entry) == {1: "Code 1", 3: "Code 3"}
    assert _issue(hass, entry) is None
    assert entry.runtime_data.update_interval is None


async def test_reconnecting_retries_without_waiting(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    pairing = homekit_device.pairing
    assert not pairing.availability_listeners  # nothing pending, nothing to listen for
    pairing.error = ASLEEP
    _delete(hass, entry, 2)
    await hass.async_block_till_done()
    assert 2 in fake_lock.codes

    pairing.error = None
    pairing.reconnected()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert 2 not in fake_lock.codes
    assert _issue(hass, entry) is None
    assert not pairing.availability_listeners


async def test_lock_that_keeps_reconnecting_is_not_hammered(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry
) -> None:
    pairing = homekit_device.pairing
    pairing.error = ASLEEP
    _delete(hass, entry, 2)
    await hass.async_block_till_done()

    async def reconnect_often() -> int:
        before = pairing.attempts
        for _ in range(10):
            pairing.reconnected()
            await hass.async_block_till_done(wait_background_tasks=True)
        return pairing.attempts - before

    # one try deletes nothing and then fails to read the list
    per_try = 2
    assert await reconnect_often() == per_try
    before = pairing.attempts
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert pairing.attempts - before == per_try
    assert await reconnect_often() == 0


async def test_no_extra_read_when_the_retry_itself_reconnects(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    pairing = homekit_device.pairing
    pairing.error = ASLEEP
    _delete(hass, entry, 2)
    await hass.async_block_till_done()

    pairing.error = None
    pairing.connection_dropped = True
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert 2 not in fake_lock.codes
    assert not pairing.connection_dropped
    attempts = pairing.attempts
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=12))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert pairing.attempts == attempts


async def test_retry_does_not_depend_on_listening(
    hass: HomeAssistant,
    homekit_device,
    entry: MockConfigEntry,
    fake_lock: FakeLock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    homekit_device.pairing.error = ASLEEP
    homekit_device.pairing.dispatcher_availability_changed = None
    _delete(hass, entry, 2)
    await hass.async_block_till_done()
    assert _issue(hass, entry)
    assert "Could not listen for Front Door reconnecting" in caplog.text
    assert "Unexpected error fetching" not in caplog.text

    homekit_device.pairing.error = None
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert 2 not in fake_lock.codes


async def test_unloading_stops_listening(hass: HomeAssistant, homekit_device, entry: MockConfigEntry) -> None:
    homekit_device.pairing.error = ASLEEP
    _delete(hass, entry, 2)
    await hass.async_block_till_done()
    assert homekit_device.pairing.availability_listeners
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not homekit_device.pairing.availability_listeners


async def test_unexpected_error_is_reported_and_retried_too(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    homekit_device.pairing.error = RuntimeError("a bug somewhere")
    _delete(hass, entry, 2)
    await hass.async_block_till_done()
    assert _issue(hass, entry)
    assert entry.runtime_data.update_interval == timedelta(minutes=5)

    homekit_device.pairing.error = None
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert 2 not in fake_lock.codes
    assert _issue(hass, entry) is None


async def test_failed_delete_is_not_adopted_again(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    """The delete fails but the read right after it works."""
    handle = fake_lock.handle

    def drop_removals(payload: bytes) -> bytes:
        if payload[2] == ac.Operation.REMOVE:
            raise ASLEEP
        return handle(payload)

    fake_lock.handle = drop_removals
    _delete(hass, entry, 2)
    await hass.async_block_till_done()
    assert entry.runtime_data.data.identifiers == [1, 2, 3]
    assert 2 not in _names(entry)
    assert _issue(hass, entry)


async def test_pending_delete_survives_a_restart(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    homekit_device.pairing.error = ASLEEP
    _delete(hass, entry, 2)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)

    homekit_device.pairing.error = None
    await _setup(hass, entry)
    assert 2 not in fake_lock.codes
    assert _issue(hass, entry) is None


async def test_deleted_while_not_loaded(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    assert await hass.config_entries.async_unload(entry.entry_id)
    _delete(hass, entry, 2)

    # the lock is still missing at the next start: say so
    devices = hass.data[KNOWN_DEVICES]
    hass.data[KNOWN_DEVICES] = {}
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert _issue(hass, entry)

    hass.data[KNOWN_DEVICES] = devices
    assert await hass.config_entries.async_unload(entry.entry_id)
    await _setup(hass, entry)
    assert fake_lock.codes == {1: "1111", 3: "3333"}
    assert _names(entry) == {1: "Code 1", 3: "Code 3"}
    assert _issue(hass, entry) is None


async def test_upgrade_deletes_nothing(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    """An entry from before 0.3.0 has no record of tracked codes."""
    assert await hass.config_entries.async_unload(entry.entry_id)
    data = {k: v for k, v in entry.data.items() if k != "tracked_codes"}
    assert data != entry.data
    hass.config_entries.async_update_entry(entry, data=data)
    await _setup(hass, entry)
    assert _names(entry) == {1: "Code 1", 2: "Cleaner", 3: "Code 3"}
    assert _removals(fake_lock) == 0
    assert entry.data["tracked_codes"] == {"1": "Code 1", "2": "Cleaner", "3": "Code 3"}


async def test_delete_during_a_refresh_leaves_no_ghost(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    listed, resume = asyncio.Event(), asyncio.Event()
    read = homekit_device.pairing.get_characteristics

    async def pause_after_list(chars):
        if chars[0][1] == STATE_IID and not resume.is_set():
            listed.set()
            await resume.wait()
        return await read(chars)

    homekit_device.pairing.get_characteristics = pause_after_list
    _delete(hass, entry, 2)
    await listed.wait()
    _delete(hass, entry, 3)
    resume.set()
    await hass.async_block_till_done()
    assert fake_lock.codes == {1: "1111"}
    assert _names(entry) == {1: "Code 1"}


async def test_remove_action_during_a_refresh_leaves_no_ghost(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    """The refresh read the list before the code was removed, and finishes after."""
    listed, resume = asyncio.Event(), asyncio.Event()
    read = homekit_device.pairing.get_characteristics

    async def pause_first_refresh(chars):
        if chars[0][1] == STATE_IID and not listed.is_set():
            listed.set()
            await resume.wait()
        return await read(chars)

    homekit_device.pairing.get_characteristics = pause_first_refresh
    refresh = hass.async_create_task(entry.runtime_data.async_refresh())
    await listed.wait()
    remove = hass.async_create_task(entry.runtime_data.async_remove_code(2))
    for _ in range(10):
        await asyncio.sleep(0)
    resume.set()
    await refresh
    await remove
    await hass.async_block_till_done()
    assert fake_lock.codes == {1: "1111", 3: "3333"}
    assert _names(entry) == {1: "Code 1", 3: "Code 3"}


async def test_deleting_several_at_once(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    fake_lock.requests.clear()
    for identifier in (1, 2, 3):
        _delete(hass, entry, identifier)
    await hass.async_block_till_done()
    assert fake_lock.codes == {}
    assert _names(entry) == {}
    assert _removals(fake_lock) == 3


async def test_refused_delete_brings_the_entry_back(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    fake_lock.refuse_removals = True
    _delete(hass, entry, 2)
    await hass.async_block_till_done()
    assert _names(entry) == {1: "Code 1", 2: "Cleaner", 3: "Code 3"}
    assert _issue(hass, entry) is None
    assert _removals(fake_lock) == 1


async def test_deleting_an_entry_whose_code_is_gone(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    del fake_lock.codes[2]
    _delete(hass, entry, 2)
    await hass.async_block_till_done()
    assert _names(entry) == {1: "Code 1", 3: "Code 3"}
    assert _issue(hass, entry) is None


async def test_remove_action_also_removes_the_entry(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock, caplog
) -> None:
    fake_lock.requests.clear()
    await hass.services.async_call(DOMAIN, "remove_code", {"identifier": 2}, blocking=True)
    await hass.async_block_till_done()
    assert _names(entry) == {1: "Code 1", 3: "Code 3"}
    assert _removals(fake_lock) == 1
    assert "Home Assistant did not delete these" not in caplog.text
    # and the lock is only read once more, not once per change to the entry
    assert sum(op == ac.Operation.LIST for op, _ in fake_lock.requests) == 1


async def test_reused_identifier_gets_the_new_name(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    """The lock dropped a code itself, then gives its identifier to a new one."""
    fake_lock.reuse_identifiers = True
    del fake_lock.codes[2]
    await entry.runtime_data.async_refresh()
    assert _names(entry)[2] == "Cleaner"

    flow = hass.config_entries.subentries
    result = await flow.async_init((entry.entry_id, SUBENTRY_CODE), context={"source": SOURCE_USER})
    result = await flow.async_configure(result["flow_id"], {CONF_LABEL: "Guest", CONF_CODE: "482915"})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert fake_lock.codes[2] == "482915"
    assert _names(entry) == {1: "Code 1", 2: "Guest", 3: "Code 3"}
    assert _removals(fake_lock) == 0


async def test_reused_identifier_is_not_deleted_later(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    """A delete is pending for an identifier the lock has since given to a new code."""
    fake_lock.reuse_identifiers = True
    homekit_device.pairing.error = ASLEEP
    _delete(hass, entry, 2)
    await hass.async_block_till_done()
    homekit_device.pairing.error = None
    del fake_lock.codes[2]

    await hass.services.async_call(DOMAIN, "add_code", {"code": "482915"}, blocking=True)
    await hass.async_block_till_done()
    assert fake_lock.codes[2] == "482915"
    assert _names(entry)[2] == "Code 2"
    assert _issue(hass, entry) is None


async def test_actions_while_the_entry_is_not_loaded(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    fake_lock.reuse_identifiers = True
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.services.async_call(DOMAIN, "remove_code", {"identifier": 2}, blocking=True)
    await hass.services.async_call(DOMAIN, "add_code", {"code": "482915"}, blocking=True)
    await _setup(hass, entry)
    assert fake_lock.codes == {1: "1111", 2: "482915", 3: "3333"}
    assert _names(entry) == {1: "Code 1", 2: "Code 2", 3: "Code 3"}


async def test_missing_code_is_reported_once(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock, caplog
) -> None:
    del fake_lock.codes[2]
    for _ in range(3):
        await entry.runtime_data.async_refresh()
    assert caplog.text.count("no longer reports access code(s) 2") == 1


async def test_removing_the_integration_keeps_the_codes(
    hass: HomeAssistant, homekit_device, entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    homekit_device.pairing.error = ASLEEP
    _delete(hass, entry, 2)
    await hass.async_block_till_done()
    homekit_device.pairing.error = None
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert fake_lock.codes == {1: "1111", 2: "2222", 3: "3333"}
    assert _issue(hass, entry) is None
