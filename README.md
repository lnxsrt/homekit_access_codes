# HomeKit Access Codes

A Home Assistant custom integration for managing keypad access codes on HomeKit
locks that expose the HomeKit **Access Code** service (`0x260`), over Thread or
Bluetooth. It works alongside the built-in
[HomeKit Device](https://www.home-assistant.io/integrations/homekit_controller/)
integration, which must already have the lock paired.

Tested with a ThorBolt MK1 (Sleekpoint Innovations). Other locks that implement
the Access Code service should work; reports welcome.

## What it does

- One config entry per lock. Its device page gets an **Access codes** sensor
  (the number of codes, with identifiers and free slots as attributes) and a
  **Refresh access codes** button.
- Each code on the lock appears as an entry under the lock on the integration
  page. **Add access code** there programs a new code; deleting an entry removes
  that code from the lock. Codes added from Apple Home or the keypad are picked
  up as "Code N" and can be renamed.
- Codes themselves are never stored by Home Assistant: only a name and the
  lock's identifier for each one.
- Service actions for scripting and diagnostics: `discover`, `get_config`,
  `list_codes`, `read_code`, `add_code`, `remove_code`, `refresh`.

The lock is polled only after changes made here, unless you set a polling
interval in the integration's options (useful if codes are also managed from
Apple Home).

## Requirements

- Home Assistant 2026.10 or later.
- The lock paired with the HomeKit Device integration.

### Locking over Thread

Locking and unlocking a HomeKit lock over **Thread** needs a fix in aiohomekit
([Jc2k/aiohomekit#593](https://github.com/Jc2k/aiohomekit/issues/593), fixed by
[Jc2k/aiohomekit#672](https://github.com/Jc2k/aiohomekit/pull/672)). Access code
management works without it, but until a Home Assistant release includes that
fix, [`scripts/apply_timed_write_fix.py`](scripts/apply_timed_write_fix.py)
patches it into a running install. On Home Assistant OS, copy it to `/config`
and run it from the SSH add-on (protection mode off):

```bash
docker exec homeassistant python3 /config/apply_timed_write_fix.py
```

Then restart Home Assistant. Run it again after every Home Assistant update.
`--check` reports the status and `--revert` restores the original file.

## Installation

### HACS

[![Open your Home Assistant instance and open this repository inside HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=lnxsrt&repository=homekit_access_codes&category=integration)

Or manually: in HACS, open the menu (top right) > **Custom repositories**, add
`https://github.com/lnxsrt/homekit_access_codes` with type **Integration**,
then download **HomeKit Access Codes**.

### Manual

Copy `custom_components/homekit_access_codes` into your Home Assistant
`config/custom_components/` folder.

### Setup

Restart Home Assistant, then add **HomeKit Access Codes** from
Settings > Devices & services. If several locks support access codes you are
asked which one; add the integration once per lock.

## Notes

- This uses HAP "write with response" on the Access Code Control Point, which
  aiohomekit does not expose publicly. It reaches into aiohomekit's transport
  internals (see `client.py`), so an aiohomekit update can break it; it has
  been checked against aiohomekit 4.0.1.
- The ThorBolt MK1 advertises 8-digit codes but silently discards them a few
  seconds later; this integration caps that model at 7 digits.

## Development

```bash
python3 -m venv .venv-test
.venv-test/bin/pip install -r requirements_test.txt
.venv-test/bin/pytest
```
