"""Setting up a lock: entities, adoption, and deleting codes via subentries."""

from datetime import timedelta

from homeassistant.components.homekit_controller.const import IDENTIFIER_ACCESSORY_ID, KNOWN_DEVICES
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.homekit_access_codes.const import DOMAIN, SUBENTRY_CODE

from .conftest import HKID, FakeLock


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _code_subentries(entry: MockConfigEntry) -> dict[int, str]:
    return {
        s.data["identifier"]: s.title for s in entry.subentries.values() if s.subentry_type == SUBENTRY_CODE
    }


async def test_setup_creates_entities_on_the_lock_device(
    hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    fake_lock.codes = {1: "1111", 2: "2222"}
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED

    state = hass.states.get("sensor.front_door_access_codes")
    assert state is not None
    assert state.state == "2"
    assert state.attributes["identifiers"] == [1, 2]
    assert state.attributes["slots_free"] == 48
    # the MK1 quirk caps the advertised 8 digits to 7
    assert state.attributes["max_length"] == 7
    # never a code in the state machine
    assert "1111" not in str(state.attributes)

    ent_reg = er.async_get(hass)
    sensor = ent_reg.async_get("sensor.front_door_access_codes")
    button = ent_reg.async_get("button.front_door_refresh_access_codes")
    assert sensor.unique_id == f"{DOMAIN}_{HKID}_count"
    assert button.unique_id == f"{DOMAIN}_{HKID}_refresh"
    # attached to homekit_controller's device rather than a new one
    assert sensor.device_id == homekit_device.registry_id
    assert len(dr.async_get(hass).devices) == 1


async def test_existing_codes_are_adopted(
    hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    fake_lock.codes = {3: "3333"}
    await _setup(hass, config_entry)
    assert _code_subentries(config_entry) == {3: "Code 3"}

    # a code added elsewhere is picked up on the next read
    fake_lock.codes[4] = "4444"
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _code_subentries(config_entry) == {3: "Code 3", 4: "Code 4"}


async def test_removing_a_subentry_deletes_the_code(
    hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    fake_lock.codes = {1: "1111", 2: "2222"}
    await _setup(hass, config_entry)
    subentry_id = next(i for i, s in config_entry.subentries.items() if s.data["identifier"] == 2)

    hass.config_entries.async_remove_subentry(config_entry, subentry_id)
    await hass.async_block_till_done()

    assert fake_lock.codes == {1: "1111"}
    assert hass.states.get("sensor.front_door_access_codes").state == "1"
    # not re-adopted
    assert _code_subentries(config_entry) == {1: "Code 1"}


async def test_code_dropped_by_the_lock_keeps_its_entry(
    hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    fake_lock.codes = {1: "1111"}
    await _setup(hass, config_entry)
    fake_lock.codes.clear()
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _code_subentries(config_entry) == {1: "Code 1"}


async def test_not_ready_until_homekit_device_is_loaded(
    hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry
) -> None:
    hass.data[KNOWN_DEVICES].clear()
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_unreachable_lock_still_loads(
    hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry
) -> None:
    async def fail(*args, **kwargs):
        from aiohomekit.exceptions import AccessoryDisconnectedError

        raise AccessoryDisconnectedError("asleep")

    homekit_device.pairing.get_characteristics = fail
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.front_door_access_codes").state == "unavailable"
    # the refresh button stays usable
    assert hass.states.get("button.front_door_refresh_access_codes").state != "unavailable"


async def test_polling_option_reloads(
    hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry
) -> None:
    await _setup(hass, config_entry)
    assert config_entry.runtime_data.update_interval is None

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_SCAN_INTERVAL: 300})
    await hass.async_block_till_done()

    assert config_entry.options == {CONF_SCAN_INTERVAL: 300}
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.update_interval == timedelta(seconds=300)


async def test_leftover_device_copy_is_removed(
    hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry
) -> None:
    """An install from before 2026.8 owns a copy of the lock's device; fold it back."""
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    copy = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(IDENTIFIER_ACCESSORY_ID, f"{HKID}:aid:1")},
        name="Front Door",
    )
    ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_{HKID}_count",
        config_entry=config_entry,
        device_id=copy.id,
        suggested_object_id="front_door_access_codes",
    )
    assert copy.id != homekit_device.registry_id

    await _setup(hass, config_entry)

    assert dev_reg.async_get(copy.id) is None
    assert ent_reg.async_get("sensor.front_door_access_codes").device_id == homekit_device.registry_id
    assert dr.async_entries_for_config_entry(dev_reg, config_entry.entry_id) == []


async def test_standalone_device_when_lock_device_missing(
    hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry
) -> None:
    dr.async_get(hass).async_remove_device(homekit_device.registry_id)
    await _setup(hass, config_entry)
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)
    assert len(devices) == 1
    assert devices[0].name == "Front Door"
    assert devices[0].model == "MK1"
