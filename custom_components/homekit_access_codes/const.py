"""Constants for HomeKit Access Codes."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "homekit_access_codes"
HOMEKIT_DOMAIN: Final = "homekit_controller"

CONF_HKID: Final = "hkid"
CONF_LABEL: Final = "label"
CONF_CODE: Final = "code"
# Every code that has had a subentry; see code_entries.py.
CONF_TRACKED: Final = "tracked_codes"

# Seconds. Shorter polling would only drain the lock's battery.
MIN_SCAN_INTERVAL: Final = 60

# Subentry types. "lock" is no longer created; see _async_remove_stray_lock_subentry.
SUBENTRY_CODE: Final = "code"
SUBENTRY_LOCK: Final = "lock"

ATTR_DEVICE: Final = "device"
ATTR_CODE: Final = "code"
ATTR_IDENTIFIER: Final = "identifier"

# Access code identifiers are 4 bytes on the wire.
MAX_IDENTIFIER: Final = 0xFFFFFFFF

# Accessories whose advertised limits are wrong. The ThorBolt MK1 reports
# max_length 8, accepts an 8-digit code, returns success with an identifier,
# and the keypad even honours it -- then the lock discards it a few seconds
# later. 7 digits persist. Verified on firmware 0.13.76 over both Thread and
# Bluetooth. Remove this once the firmware is fixed.
MAX_LENGTH_QUIRKS: Final[dict[tuple[str, str], int]] = {
    ("Sleekpoint Innovations", "MK1"): 7,
}
