"""Service actions."""

from aiohomekit.exceptions import AccessoryDisconnectedError
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser
import voluptuous as vol

from custom_components.homekit_access_codes.const import DOMAIN

from .conftest import CONTROL_IID, HKID, FakeLock


@pytest.fixture
async def services(hass: HomeAssistant, homekit_device) -> None:
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()


async def _call(hass: HomeAssistant, service: str, **data):
    return await hass.services.async_call(DOMAIN, service, data, blocking=True, return_response=True)


async def test_discover(hass: HomeAssistant, services) -> None:
    result = await _call(hass, "discover")
    assert result["count"] == 1
    device = result["devices"][0]
    assert device["key"] == HKID
    assert device["supports_access_codes"] is True
    assert device["iids"]["control_iid"] == CONTROL_IID


async def test_get_config(hass: HomeAssistant, services) -> None:
    result = await _call(hass, "get_config")
    assert (result["min_length"], result["max_length"], result["max_codes"]) == (4, 7, 50)


async def test_add_list_read_remove(hass: HomeAssistant, services, fake_lock: FakeLock) -> None:
    added = await _call(hass, "add_code", code="482915")
    assert added["identifier"] == 1
    assert added["changed"] is True

    listed = await _call(hass, "list_codes")
    assert [c["identifier"] for c in listed["codes"]] == [1]
    assert listed["codes_withheld_by_lock"] is True

    read = await _call(hass, "read_code", identifier=1)
    assert read["code"] == "482915"
    assert read["identifier_width"] == 4

    removed = await _call(hass, "remove_code", identifier=1)
    assert removed["identifier"] == 1
    assert fake_lock.codes == {}


async def test_remove_unknown_identifier(hass: HomeAssistant, services) -> None:
    with pytest.raises(HomeAssistantError, match="no access code with identifier 9"):
        await _call(hass, "remove_code", identifier=9)


async def test_device_by_registry_id_and_by_name(hass: HomeAssistant, services, homekit_device) -> None:
    assert (await _call(hass, "get_config", device=homekit_device.registry_id))["device"] == "Front Door"
    assert (await _call(hass, "get_config", device="front"))["device"] == "Front Door"
    with pytest.raises(HomeAssistantError, match="No HomeKit device matching"):
        await _call(hass, "get_config", device="garage")


async def test_add_refreshes_the_configured_lock(
    hass: HomeAssistant, services, config_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.front_door_access_codes").state == "0"

    await _call(hass, "add_code", code="482915")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.front_door_access_codes").state == "1"

    refreshed = await _call(hass, "refresh")
    assert refreshed["locks"]["Front Door"]["count"] == 1


async def test_refresh_without_locks(hass: HomeAssistant, services) -> None:
    with pytest.raises(HomeAssistantError, match="No locks are set up"):
        await _call(hass, "refresh")


async def test_refresh_does_not_return_an_old_read(
    hass: HomeAssistant, services, homekit_device, config_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    fake_lock.codes = {1: "1111"}
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    homekit_device.pairing.error = AccessoryDisconnectedError("asleep")
    with pytest.raises(HomeAssistantError, match="Could not read access codes from Front Door"):
        await _call(hass, "refresh")


@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("list_codes", {}),
        ("read_code", {"identifier": 1}),
        ("add_code", {"code": "482915"}),
        ("remove_code", {"identifier": 1}),
    ],
)
async def test_code_actions_need_an_admin(
    hass: HomeAssistant, services, fake_lock: FakeLock, service: str, data: dict
) -> None:
    fake_lock.codes = {1: "1111"}
    user = MockUser(is_owner=False, groups=[]).add_to_hass(hass)
    admin = MockUser(is_owner=True).add_to_hass(hass)

    async def call(context: Context) -> None:
        await hass.services.async_call(
            DOMAIN, service, data, blocking=True, return_response=True, context=context
        )

    with pytest.raises(Unauthorized):
        await call(Context(user_id=user.id))
    assert fake_lock.codes == {1: "1111"}
    await call(Context(user_id=admin.id))


@pytest.mark.parametrize("code", ["12a4", "\uff14\uff18\uff12\uff19", "1234\n", ""])
async def test_add_code_wants_plain_digits(hass: HomeAssistant, services, code: str) -> None:
    with pytest.raises(vol.Invalid):
        await _call(hass, "add_code", code=code)
