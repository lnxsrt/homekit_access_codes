"""The control point codec, without Home Assistant."""

import pytest

from custom_components.homekit_access_codes import access_code as ac
from custom_components.homekit_access_codes.client import redact


def test_add_request_round_trip() -> None:
    payload = ac.encode_add_request("482915")
    assert payload == b"\x01\x01\x03" + b"\x02\x08" + b"\x02\x06482915"


def test_remove_request_identifier_width() -> None:
    assert ac.encode_remove_request(5) == b"\x01\x01\x05\x02\x06\x01\x04\x05\x00\x00\x00"
    assert ac.encode_remove_request(5, width=1) == b"\x01\x01\x05\x02\x03\x01\x01\x05"


def test_decode_bulk_list_response() -> None:
    body = (
        ac._tlv(ac.T_OPERATION, b"\x01")
        + ac._tlv(ac.T_RESPONSE, ac._tlv(ac.T_IDENTIFIER, (1).to_bytes(4, "little")))
        + ac.SEPARATOR
        + ac._tlv(ac.T_RESPONSE, ac._tlv(ac.T_IDENTIFIER, (7).to_bytes(4, "little")))
    )
    operation, codes = ac.decode_response(body)
    assert operation is ac.Operation.LIST
    assert [c.identifier for c in codes] == [1, 7]
    assert all(c.ok and c.status is None and c.code is None for c in codes)


def test_unknown_status_and_operation_do_not_crash() -> None:
    body = ac._tlv(ac.T_OPERATION, b"\x63") + ac._tlv(
        ac.T_RESPONSE, ac._tlv(ac.T_IDENTIFIER, b"\x01") + ac._tlv(ac.T_STATUS, b"\x63")
    )
    operation, codes = ac.decode_response(body)
    assert operation is None
    assert codes[0].status is ac.StatusCode.UNKNOWN
    assert not codes[0].ok


def test_supported_configuration_and_validation() -> None:
    cfg = ac.decode_supported_configuration(
        ac._tlv(1, b"\x01") + ac._tlv(2, b"\x04") + ac._tlv(3, b"\x08") + ac._tlv(4, b"\x64\x00")
    )
    assert (cfg.min_length, cfg.max_length, cfg.max_codes) == (4, 8, 100)
    cfg.validate("1234")
    for code, status in (
        ("123", ac.StatusCode.SMALLER_THAN_MIN_LENGTH),
        ("123456789", ac.StatusCode.LARGER_THAN_MAX_LENGTH),
        ("12a4", ac.StatusCode.INVALID_CHARACTER),
    ):
        with pytest.raises(ac.AccessCodeError) as err:
            cfg.validate(code)
        assert err.value.status is status


def test_redact_never_logs_the_code() -> None:
    text = redact(ac.encode_add_request("482915"))
    assert "482915" not in text
    assert "343832393135" not in text  # nor its hex
    assert "6 digits redacted" in text
