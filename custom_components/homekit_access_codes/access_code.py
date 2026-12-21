"""
HomeKit Access Code Control Point codec.

Encodes/decodes the TLV8 payloads used by the HAP Access Code service (0x260)
to list, read, add and remove keypad access codes on a lock.

Protocol reference: https://github.com/rednblkx/homekit-lock-access-code
(reverse engineered, so treat edge cases with suspicion).

Example layout (ThorBolt MK1; iids differ between accessories):
    service 16384  00000260  Access Code
      iid   16387  00000261  Supported Configuration   (pr)
      iid   16388  00000262  Control Point             (pr, pw)
      iid   16389  00000263  Configuration State       (pr, ev)
      iid   16390  000000B0  Active                    (pr, pw, ev)
"""

from __future__ import annotations

from dataclasses import dataclass
import enum


class Operation(enum.IntEnum):
    LIST = 1
    READ = 2
    ADD = 3
    UPDATE = 4
    REMOVE = 5


class StatusCode(enum.IntEnum):
    SUCCESS = 0
    UNKNOWN = 1
    EXCEEDED_MAX_CODES = 2
    TOO_MANY_BULK_OPERATIONS = 3
    DUPLICATE_CODE = 4
    SMALLER_THAN_MIN_LENGTH = 5
    LARGER_THAN_MAX_LENGTH = 6
    INVALID_CHARACTER = 7
    INVALID_REQUEST = 8
    DOES_NOT_EXIST = 9

    @property
    def description(self) -> str:
        return {
            0: "Success",
            1: "Unknown error",
            2: "Exceeded maximum allowed access codes",
            3: "Too many bulk operations",
            4: "Duplicate access code",
            5: "Code shorter than minimum length",
            6: "Code longer than maximum length",
            7: "Invalid character in code",
            8: "Invalid request",
            9: "Access code does not exist",
        }.get(self.value, f"Unknown status {self.value}")


# Root TLV types
T_OPERATION = 0x01
T_REQUEST = 0x02
T_RESPONSE = 0x03

# Request/response sub-TLV types
T_IDENTIFIER = 0x01
T_ACCESS_CODE = 0x02
T_FLAGS = 0x03
T_STATUS = 0x04

# Supported-configuration sub-TLV types
T_CHARACTER_SET = 0x01
T_MIN_LENGTH = 0x02
T_MAX_LENGTH = 0x03
T_MAX_CODES = 0x04

SEPARATOR = b"\x00\x00"


class MalformedReplyError(ValueError):
    """Raised when a payload is not valid TLV8."""


class AccessCodeError(Exception):
    """Raised when the lock reports a non-success status for an operation."""

    def __init__(self, status: StatusCode, identifier: int | None = None):
        self.status = status
        self.identifier = identifier
        super().__init__(status.description)


@dataclass
class AccessCode:
    # None when the lock left it out, which is not the same as identifier 0
    identifier: int | None
    code: str | None
    flags: int | None
    status: StatusCode | None

    @property
    def ok(self) -> bool:
        """True unless the lock explicitly reported a failure.

        A missing status is not success -- some firmware (the ThorBolt MK1
        among them) omits status and code entirely from LIST responses. Treat
        absence as "nothing reported" rather than inventing a result.
        """
        return self.status is None or self.status == StatusCode.SUCCESS

    @property
    def status_text(self) -> str:
        return self.status.description if self.status is not None else "not reported"


@dataclass
class SupportedConfiguration:
    character_set: int
    min_length: int
    max_length: int
    max_codes: int

    def validate(self, code: str) -> None:
        """Check a code client-side so we fail before touching the lock."""
        # isdigit alone also accepts characters such as "²" and full-width digits
        if not (code.isascii() and code.isdigit()):
            raise AccessCodeError(StatusCode.INVALID_CHARACTER)
        if len(code) < self.min_length:
            raise AccessCodeError(StatusCode.SMALLER_THAN_MIN_LENGTH)
        if len(code) > self.max_length:
            raise AccessCodeError(StatusCode.LARGER_THAN_MAX_LENGTH)


# aiohomekit has a TLV codec too, but it writes everything it handles to the
# debug log. These payloads contain door codes, so they never go through it.


def tlv(type_: int, value: bytes) -> bytes:
    """Encode one TLV8 entry, fragmenting values longer than 255 bytes."""
    if not value:
        return bytes([type_, 0])
    out = b""
    for i in range(0, len(value), 255):
        chunk = value[i : i + 255]
        out += bytes([type_, len(chunk)]) + chunk
    return out


def decode_tlv(data: bytes) -> list[tuple[int, bytes]]:
    """Decode TLV8, joining consecutive entries of the same type."""
    data = bytes(data)
    out: list[tuple[int, bytes]] = []
    pos = 0
    while pos < len(data):
        if pos + 2 > len(data) or pos + 2 + data[pos + 1] > len(data):
            # no payload in the message: it could contain a code
            raise MalformedReplyError(f"TLV entry at byte {pos} runs past the end ({len(data)} bytes)")
        type_, length = data[pos], data[pos + 1]
        value = data[pos + 2 : pos + 2 + length]
        if out and out[-1][0] == type_:
            out[-1] = (type_, out[-1][1] + value)
        else:
            out.append((type_, value))
        pos += 2 + length
    return out


# --------------------------------------------------------------------------
# Requests
# --------------------------------------------------------------------------


def encode_list_request() -> bytes:
    return tlv(T_OPERATION, bytes([Operation.LIST]))


def encode_identifier(identifier: int, width: int = 4) -> bytes:
    """Encode an access code identifier.

    The ThorBolt MK1 reports identifiers as 4-byte little-endian values, which
    is what we mirror by default. Some firmware uses a single byte, so width is
    adjustable and callers can retry narrower on "does not exist".
    """
    return identifier.to_bytes(width, "little")


def encode_read_request(identifiers: list[int], width: int = 4) -> bytes:
    inner = [tlv(T_REQUEST, tlv(T_IDENTIFIER, encode_identifier(i, width))) for i in identifiers]
    return tlv(T_OPERATION, bytes([Operation.READ])) + SEPARATOR.join(inner)


def encode_read_request_one(identifier: int, width: int = 4) -> bytes:
    """Single-identifier READ, convenience wrapper matching the remove signature."""
    return encode_read_request([identifier], width)


def encode_add_request(code: str) -> bytes:
    return tlv(T_OPERATION, bytes([Operation.ADD])) + tlv(T_REQUEST, tlv(T_ACCESS_CODE, code.encode("ascii")))


def encode_remove_request(identifier: int, width: int = 4) -> bytes:
    return tlv(T_OPERATION, bytes([Operation.REMOVE])) + tlv(
        T_REQUEST, tlv(T_IDENTIFIER, encode_identifier(identifier, width))
    )


# --------------------------------------------------------------------------
# Responses
# --------------------------------------------------------------------------


def decode_response(data: bytes) -> tuple[Operation | None, list[AccessCode]]:
    """Parse a control point response into its operation and access codes.

    Bulk responses carry several T_RESPONSE entries separated by a 2-byte
    zero padding, which keeps the TLV decoder from merging them.
    """
    operation: Operation | None = None
    codes: list[AccessCode] = []

    for type_, value in decode_tlv(data):
        if type_ == T_OPERATION and value:
            try:
                operation = Operation(value[0])
            except ValueError:
                operation = None
        elif type_ == T_RESPONSE:
            codes.append(_decode_entry(value))

    return operation, codes


def _decode_entry(buf: bytes) -> AccessCode:
    fields = dict(decode_tlv(buf))
    raw_identifier = fields.get(T_IDENTIFIER)
    raw_code = fields.get(T_ACCESS_CODE)
    raw_flags = fields.get(T_FLAGS)
    raw_status = fields.get(T_STATUS)

    return AccessCode(
        identifier=int.from_bytes(raw_identifier, "little") if raw_identifier else None,
        code=raw_code.decode("ascii", errors="replace") if raw_code else None,
        flags=int.from_bytes(raw_flags, "little") if raw_flags is not None else None,
        status=_status(raw_status[0]) if raw_status else None,
    )


def _status(value: int) -> StatusCode:
    try:
        return StatusCode(value)
    except ValueError:
        return StatusCode.UNKNOWN


def decode_supported_configuration(data: bytes) -> SupportedConfiguration:
    fields = dict(decode_tlv(data))

    def num(key: int, default: int) -> int:
        raw = fields.get(key)
        return int.from_bytes(raw, "little") if raw else default

    return SupportedConfiguration(
        character_set=num(T_CHARACTER_SET, 1),  # 1 = arabic numerals
        min_length=num(T_MIN_LENGTH, 4),
        max_length=num(T_MAX_LENGTH, 8),
        max_codes=num(T_MAX_CODES, 0),
    )
