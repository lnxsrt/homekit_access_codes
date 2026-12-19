"""Coordinator keeping one lock's access code inventory fresh."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import AccessCodeClient
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

type AccessCodesConfigEntry = ConfigEntry[AccessCodeCoordinator]


@dataclass
class AccessCodeInventory:
    """What the lock reported on the last read. Identifiers only, never codes."""

    identifiers: list[int]
    configuration_state: int | None
    min_length: int
    max_length: int
    max_codes: int

    @property
    def count(self) -> int:
        return len(self.identifiers)

    @property
    def slots_free(self) -> int | None:
        return max(self.max_codes - self.count, 0) if self.max_codes else None

    def as_dict(self) -> dict[str, object]:
        return {
            "count": self.count,
            "identifiers": self.identifiers,
            "configuration_state": self.configuration_state,
            "min_length": self.min_length,
            "max_length": self.max_length,
            "max_codes": self.max_codes,
            "slots_free": self.slots_free,
        }


def scan_interval(entry: ConfigEntry) -> timedelta | None:
    """Polling is opt-in: 0 (the default) means refresh only after changes."""
    seconds = entry.options.get(CONF_SCAN_INTERVAL, entry.data.get(CONF_SCAN_INTERVAL, 0))
    return timedelta(seconds=seconds) if seconds else None


class AccessCodeCoordinator(DataUpdateCoordinator[AccessCodeInventory]):
    """Keeps a lock's access code inventory fresh.

    The lock is battery powered and a Thread child, and the code list only
    changes when someone changes it, so this refreshes after our own writes
    rather than on a timer unless the user sets a polling interval.
    """

    config_entry: AccessCodesConfigEntry

    def __init__(self, hass: HomeAssistant, entry: AccessCodesConfigEntry, client: AccessCodeClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=scan_interval(entry),
        )
        self.client = client
        # Set while a subentry flow is adding a code, so reconciliation does not
        # adopt the new identifier under a generic name before the flow can
        # attach the name the user typed.
        self.suppress_adoption = False
        # Which identifier each subentry held when last seen; see
        # _async_entry_updated in __init__.py.
        self.subentry_snapshot: dict[str, int | None] = {}

    async def _async_update_data(self) -> AccessCodeInventory:
        try:
            cfg = await self.client.read_configuration()
            _operation, codes, _raw = await self.client.list_codes()
            state = await self.client.configuration_state()
        except HomeAssistantError as err:
            raise UpdateFailed(str(err)) from err

        return AccessCodeInventory(
            identifiers=[c.identifier for c in codes],
            configuration_state=state,
            min_length=cfg.min_length,
            max_length=cfg.max_length,
            max_codes=cfg.max_codes,
        )
