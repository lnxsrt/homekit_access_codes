"""Coordinator keeping one lock's access code inventory fresh."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .access_code import AccessCode
from .client import AccessCodeClient, CodeNotFoundError, LockRefusedError
from .code_entries import forget_code, pending_removals, update_removal_issue
from .const import DOMAIN, MIN_SCAN_INTERVAL

_LOGGER = logging.getLogger(__name__)

type AccessCodesConfigEntry = ConfigEntry[AccessCodeCoordinator]

# How often to try again when a deleted code could not be removed from the lock.
REMOVAL_RETRY_INTERVAL = timedelta(minutes=5)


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
    return timedelta(seconds=max(seconds, MIN_SCAN_INTERVAL)) if seconds else None


class AccessCodeCoordinator(DataUpdateCoordinator[AccessCodeInventory]):
    """Keeps a lock's access code inventory fresh.

    The lock is battery powered and a Thread child, and the code list only
    changes when someone changes it, so this refreshes after our own writes
    rather than on a timer unless the user sets a polling interval.

    Every change to the lock goes through here under one asyncio lock, so a
    code list read before a change is never applied after it.
    """

    config_entry: AccessCodesConfigEntry

    def __init__(self, hass: HomeAssistant, entry: AccessCodesConfigEntry, client: AccessCodeClient) -> None:
        self.poll_interval = scan_interval(entry)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=self.poll_interval,
        )
        self.client = client
        self._lock = asyncio.Lock()
        # Set while this class is changing the entry itself, so the update
        # listener does not mistake that for the user deleting a code.
        self.updating_entry = False
        # New codes a subentry flow is about to name, so reconciliation does
        # not adopt them under a generic name first.
        self.being_named: set[int] = set()
        # Names for codes that reappear because the lock refused to delete them.
        self.names_to_restore: dict[int, str] = {}
        # Codes already reported as missing from the lock, to report them once.
        self.reported_missing: set[int] = set()

    @contextmanager
    def _updating_entry(self) -> Iterator[None]:
        previous, self.updating_entry = self.updating_entry, True
        try:
            yield
        finally:
            self.updating_entry = previous

    async def async_add_code(self, code: str, *, will_be_named: bool = False) -> AccessCode:
        """Program a code. The caller refreshes afterwards."""
        async with self._lock:
            added = await self.client.add_code(code)
            # The lock may hand out an identifier it used before. Whatever we
            # still had under that identifier was a different, deleted code.
            self._forget(added.identifier)
            if will_be_named:
                self.being_named.add(added.identifier)
        return added

    async def async_remove_code(self, identifier: int) -> AccessCode:
        """Delete a code and its entry. The caller refreshes afterwards."""
        async with self._lock:
            try:
                removed = await self.client.remove_code(identifier)
            except CodeNotFoundError:
                self._forget(identifier)
                raise
            self._forget(identifier)
        return removed

    def _forget(self, identifier: int) -> None:
        with self._updating_entry():
            forget_code(self.hass, self.config_entry, identifier)

    async def _async_update_data(self) -> AccessCodeInventory:
        async with self._lock:
            await self._async_process_removals()
            try:
                cfg = await self.client.read_configuration()
                _operation, codes = await self.client.list_codes()
                state = await self.client.configuration_state()
            except HomeAssistantError as err:
                raise UpdateFailed(str(err)) from err

        return AccessCodeInventory(
            identifiers=[c.identifier for c in codes if c.identifier is not None],
            configuration_state=state,
            min_length=cfg.min_length,
            max_length=cfg.max_length,
            max_codes=cfg.max_codes,
        )

    async def _async_process_removals(self) -> None:
        """Delete from the lock every code whose entry the user deleted."""
        entry = self.config_entry
        with self._updating_entry():
            # looked up again each time round, to include entries deleted meanwhile
            while pending := pending_removals(entry):
                identifier, name = next(iter(pending.items()))
                try:
                    await self.client.remove_code(identifier)
                except CodeNotFoundError:
                    _LOGGER.debug("Access code %s was already gone from %s", identifier, entry.title)
                except LockRefusedError as err:
                    _LOGGER.warning(
                        "%s would not delete access code %s (%s): %s", entry.title, identifier, name, err
                    )
                    self.names_to_restore[identifier] = name
                except HomeAssistantError as err:
                    _LOGGER.warning(
                        "Could not delete access code %s (%s) from %s, so it may still work. Will try again: %s",
                        identifier,
                        name,
                        entry.title,
                        err,
                    )
                    break
                except Exception:
                    # Whatever went wrong, the code may still open the door. Do
                    # not let it get in the way of the retry and the message.
                    _LOGGER.exception(
                        "Unexpected error deleting access code %s (%s) from %s, so it may still work. "
                        "Will try again",
                        identifier,
                        name,
                        entry.title,
                    )
                    break
                forget_code(self.hass, entry, identifier)

        update_removal_issue(self.hass, entry)
        intervals = [self.poll_interval, REMOVAL_RETRY_INTERVAL if pending_removals(entry) else None]
        self.update_interval = min((i for i in intervals if i is not None), default=None)
