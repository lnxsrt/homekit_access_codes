"""Config flow, options flow, and the add-code subentry flow."""

from types import SimpleNamespace

from aiohomekit.exceptions import AccessoryDisconnectedError
from homeassistant.components.homekit_controller.const import KNOWN_DEVICES
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.homekit_access_codes.const import (
    CONF_CODE,
    CONF_HKID,
    CONF_LABEL,
    DOMAIN,
    SUBENTRY_CODE,
)

from .conftest import HKID, FakeCoAPPairing, FakeLock, accessories


async def test_single_lock_is_added_without_asking(hass: HomeAssistant, homekit_device) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Front Door"
    assert result["data"][CONF_HKID] == HKID
    assert result["result"].unique_id == HKID


async def test_choose_between_locks_and_skip_other_devices(hass: HomeAssistant, homekit_device) -> None:
    hass.data[KNOWN_DEVICES]["11:22"] = SimpleNamespace(
        unique_id="11:22", pairing=FakeCoAPPairing(FakeLock(), accessories("Back Door")), config_entry=None
    )
    hass.data[KNOWN_DEVICES]["33:44"] = SimpleNamespace(
        unique_id="33:44",
        pairing=FakeCoAPPairing(FakeLock(), accessories("Lamp", access_codes=False)),
        config_entry=None,
    )
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    options = result["data_schema"].schema[CONF_HKID].config["options"]
    assert {o["label"] for o in options} == {"Front Door", "Back Door"}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HKID: "11:22"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Back Door"


async def test_no_locks(hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry) -> None:
    # the only lock is already configured
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_locks"


async def _start_add_code(hass: HomeAssistant, entry: MockConfigEntry):
    return await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_CODE), context={"source": SOURCE_USER}
    )


async def test_add_code_subentry(
    hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    fake_lock.codes = {1: "1111"}
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    result = await _start_add_code(hass, config_entry)
    assert result["type"] is FlowResultType.FORM
    assert result["description_placeholders"] == {"min_length": "4", "max_length": "7", "slots_free": "49"}

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_LABEL: " Dog walker ", CONF_CODE: "482915"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY

    assert fake_lock.codes == {1: "1111", 2: "482915"}
    titles = {s.data["identifier"]: s.title for s in config_entry.subentries.values()}
    # named by the user, not adopted as "Code 2", and the code itself not stored
    assert titles == {1: "Code 1", 2: "Dog walker"}
    assert "482915" not in str([s.as_dict() for s in config_entry.subentries.values()])
    assert hass.states.get("sensor.front_door_access_codes").state == "2"


async def test_add_code_rejected(
    hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    fake_lock.codes = {1: "1111"}
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    # too long for the MK1, a duplicate, and digits that are not 0-9
    for code in ("12345678", "1111", "\uff14\uff18\uff12\uff19", "\xb2\xb3\xb9\xb2"):
        result = await _start_add_code(hass, config_entry)
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {CONF_LABEL: "x", CONF_CODE: code}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {CONF_CODE: "rejected"}
    assert fake_lock.codes == {1: "1111"}


async def test_add_code_when_not_loaded(
    hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry
) -> None:
    result = await _start_add_code(hass, config_entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_loaded"


async def test_add_code_when_unreachable(
    hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry
) -> None:
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    homekit_device.pairing.error = AccessoryDisconnectedError("asleep")
    result = await _start_add_code(hass, config_entry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_LABEL: "x", CONF_CODE: "482915"}
    )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_polling_minimum(hass: HomeAssistant, homekit_device, config_entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    options = hass.config_entries.options
    result = await options.async_init(config_entry.entry_id)
    result = await options.async_configure(result["flow_id"], {CONF_SCAN_INTERVAL: 5})
    assert result["errors"] == {CONF_SCAN_INTERVAL: "too_short"}
    result = await options.async_configure(result["flow_id"], {CONF_SCAN_INTERVAL: 60})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    # a shorter interval saved by an earlier version is raised to the minimum
    hass.config_entries.async_update_entry(config_entry, options={CONF_SCAN_INTERVAL: 5})
    await hass.async_block_till_done()
    assert config_entry.runtime_data.update_interval.total_seconds() == 60
