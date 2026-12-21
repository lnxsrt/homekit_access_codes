"""Which codes Home Assistant has entries for, and which it still has to delete.

Each access code is a subentry, and deleting the subentry has to delete the
code from the lock. The lock may be out of reach at that moment, or this
integration may not be loaded, so the config entry also keeps its own list of
every code it has had a subentry for ("tracked"). A tracked code without a
subentry is one the user deleted that may still open the door.

Both halves live in the same stored config entry, so a restart or a restored
backup cannot make them disagree.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import ATTR_IDENTIFIER, CONF_TRACKED, DOMAIN, SUBENTRY_CODE


def entry_codes(entry: ConfigEntry) -> dict[int, str]:
    """Identifier and name of every code that has a subentry."""
    return {
        subentry.data[ATTR_IDENTIFIER]: subentry.title
        for subentry in entry.subentries.values()
        if subentry.subentry_type == SUBENTRY_CODE and subentry.data.get(ATTR_IDENTIFIER) is not None
    }


def _tracked(entry: ConfigEntry) -> dict[int, str]:
    # the keys are strings in storage, because JSON has no integer keys
    return {int(identifier): name for identifier, name in entry.data.get(CONF_TRACKED, {}).items()}


def pending_removals(entry: ConfigEntry) -> dict[int, str]:
    """Codes whose entry was deleted but which are not known to be off the lock."""
    current = entry_codes(entry)
    return {i: name for i, name in _tracked(entry).items() if i not in current}


@callback
def _store(hass: HomeAssistant, entry: ConfigEntry, tracked: dict[int, str]) -> None:
    data = {str(identifier): tracked[identifier] for identifier in sorted(tracked)}
    if data != entry.data.get(CONF_TRACKED):
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_TRACKED: data})


@callback
def track_codes(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remember every code that has a subentry now, under its current name."""
    _store(hass, entry, _tracked(entry) | entry_codes(entry))


@callback
def forget_code(hass: HomeAssistant, entry: ConfigEntry, identifier: int) -> None:
    """Drop all record of a code that is no longer on the lock.

    Home Assistant runs update listeners from inside each of these two calls,
    and in between them the code looks like one waiting to be deleted. Callers
    with a loaded entry go through the coordinator, which holds the listener
    off until both are done.
    """
    for subentry_id, subentry in list(entry.subentries.items()):
        if subentry.subentry_type == SUBENTRY_CODE and subentry.data.get(ATTR_IDENTIFIER) == identifier:
            hass.config_entries.async_remove_subentry(entry, subentry_id)
    _store(hass, entry, {i: name for i, name in _tracked(entry).items() if i != identifier})


def _issue_id(entry: ConfigEntry) -> str:
    return f"pending_removal_{entry.entry_id}"


@callback
def update_removal_issue(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Tell the user about deleted codes that may still open the door."""
    if not (pending := pending_removals(entry)):
        clear_removal_issue(hass, entry)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(entry),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="pending_removal",
        translation_placeholders={"lock": entry.title, "codes": ", ".join(pending.values())},
    )


@callback
def clear_removal_issue(hass: HomeAssistant, entry: ConfigEntry) -> None:
    ir.async_delete_issue(hass, DOMAIN, _issue_id(entry))
