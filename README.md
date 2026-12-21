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
  that code from the lock. Codes that were already on the lock, or that were
  added outside Home Assistant, are picked up as "Code N" and can be renamed.
- If the lock can't be reached when you delete an entry, Home Assistant removes
  the code once the lock is back, usually within a minute or two, and shows a
  message under Settings > Repairs until then.
- Codes added on the integration page are sent to the lock and not kept: Home
  Assistant stores only a name and the lock's identifier for each one. See
  [Privacy](#privacy) for actions and debug logs.
- Service actions for scripting and diagnostics: `discover`, `get_config`,
  `list_codes`, `read_code`, `add_code`, `remove_code`, `refresh`.

The code list is re-read after every change made here, and not otherwise unless
you set a polling interval (60 seconds or more) in the integration's options.
Polling is only worth it if codes can change outside Home Assistant, for
example from the lock's keypad or the manufacturer's app, if your lock supports
that. Once Home Assistant holds the lock's HomeKit pairing, Apple Home can't
manage its codes.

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

## Privacy

- Home Assistant records the data of every action call in its database, so a
  code passed to the `add_code` action stays there until it is purged (10 days
  by default). Add codes from the integration page to avoid that.
- `read_code` returns the code itself, so it can end up in the trace of a
  script or automation that calls it.
- `list_codes`, `read_code`, `add_code` and `remove_code` need an administrator.
  Automations that run on their own are not affected, but a script or dashboard
  button that uses them fails for other users.
- This integration masks codes in its own debug log. On Bluetooth, aiohomekit's
  debug log does include them, so check a log before sharing it.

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
