#!/usr/bin/env python3
"""
Apply the CoAP timed-write fix to aiohomekit in place.

Fixes: HomeKit-over-Thread accessories reject writes to characteristics that
declare the "tw" permission (locks, garage doors, alarm panels) with PDU
status 6 (Invalid request), because the CoAP transport always sends a plain
CHAR_WRITE instead of the two-step timed write procedure.
Upstream: https://github.com/Jc2k/aiohomekit/issues/593

This applies the same change as the upstream pull request, for use until a
Home Assistant release ships an aiohomekit that includes it.

On Home Assistant OS, run it inside the Home Assistant container, e.g. from
the SSH add-on (with protection mode off):

    docker exec -it homeassistant python3 /config/apply_timed_write_fix.py

Usage:
    apply_timed_write_fix.py            # apply
    apply_timed_write_fix.py --check    # report status only
    apply_timed_write_fix.py --revert   # restore the backup

Every Home Assistant update replaces the container and removes the fix, so
run it again after updating (and restart Home Assistant).

Needs no git and no patch binary. Makes a .orig backup before touching
anything, and refuses to write a file that does not compile. If an earlier
version of this fix is installed, it is replaced.
"""

import argparse
import importlib.util
from pathlib import Path
import py_compile
import shutil
import sys
import tempfile

TESTED_VERSION = "4.0.1"

# Present once this version of the fix (or the upstream fix) is installed.
MARKER = "async def post_timed_write("
# Present if the first version of this script was used.
OLD_MARKER = "TIMED_WRITE_TTL"

# (description, exact original text, replacement text)
EDITS = [
    (
        'add the TIMED_WRITE_TTL constant',
        r'''logger = logging.getLogger(__name__)

''',
        r'''logger = logging.getLogger(__name__)

# TTL for the HAP timed write procedure, in units of 100ms (0x1e == 3.0s).
# This matches the value used by the BLE transport.
TIMED_WRITE_TTL = b"\x1e"

''',
    ),
    (
        'hold the session lock across prepare and execute',
        r'''    async def post_bytes(self, payload: bytes, timeout: int = 16.0):
        async with self.lock:
            payload = self.encrypt(payload)

            try:
                request = Message(code=Code.POST, payload=payload, uri=self.uri)
                async with asyncio_timeout(timeout):
                    response = await self.coap_ctx.request(request).response
            except (NetworkError, asyncio.TimeoutError):
                logger.debug("%s: Did not receive a reply; end of session.", self.uri)
                if self.coap_ctx:
                    await self.coap_ctx.shutdown()
                    self.coap_ctx = None
                raise AccessoryDisconnectedError("Request timeout")

            if response.code == Code.NOT_FOUND:
                # maybe the accessory lost power or was otherwise rebooted
                logger.debug("CoAP POST returned 404, our session is gone.")
                await self.coap_ctx.shutdown()
                self.coap_ctx = None
            elif response.code != Code.CHANGED:
                logger.warning(f"CoAP POST returned unexpected code {response}")

            return await self._decrypt_response(response)

    async def post(self, opcode: OpCode, iid: int, data: bytes) -> tuple[int, bytes | PDUStatus]:
        tid = random.randint(1, 254)
        req_pdu = encode_pdu(opcode, tid, iid, data)
        res_pdu = await self.post_bytes(req_pdu)
        return decode_pdu(tid, res_pdu)

    async def post_all(self, opcode: OpCode, iids: list[int], data: list[bytes]) -> list[bytes | PDUStatus]:
        req_pdu = encode_all_pdus(opcode, iids, data)
        res_pdu = await self.post_bytes(req_pdu)
        return decode_all_pdus(0, res_pdu)

''',
        r'''    async def post_bytes(self, payload: bytes, timeout: int = 16.0):
        async with self.lock:
            return await self._post_bytes_locked(payload, timeout)

    async def _post_bytes_locked(self, payload: bytes, timeout: float = 16.0):
        """Send one request. The caller must hold self.lock."""
        payload = self.encrypt(payload)

        try:
            request = Message(code=Code.POST, payload=payload, uri=self.uri)
            async with asyncio_timeout(timeout):
                response = await self.coap_ctx.request(request).response
        except (NetworkError, asyncio.TimeoutError):
            logger.debug("%s: Did not receive a reply; end of session.", self.uri)
            if self.coap_ctx:
                await self.coap_ctx.shutdown()
                self.coap_ctx = None
            raise AccessoryDisconnectedError("Request timeout")

        if response.code == Code.NOT_FOUND:
            # maybe the accessory lost power or was otherwise rebooted
            logger.debug("CoAP POST returned 404, our session is gone.")
            await self.coap_ctx.shutdown()
            self.coap_ctx = None
        elif response.code != Code.CHANGED:
            logger.warning(f"CoAP POST returned unexpected code {response}")

        return await self._decrypt_response(response)

    async def post(self, opcode: OpCode, iid: int, data: bytes) -> tuple[int, bytes | PDUStatus]:
        tid = random.randint(1, 254)
        req_pdu = encode_pdu(opcode, tid, iid, data)
        res_pdu = await self.post_bytes(req_pdu)
        return decode_pdu(tid, res_pdu)

    async def post_all(self, opcode: OpCode, iids: list[int], data: list[bytes]) -> list[bytes | PDUStatus]:
        req_pdu = encode_all_pdus(opcode, iids, data)
        res_pdu = await self.post_bytes(req_pdu)
        return decode_all_pdus(0, res_pdu)

    async def post_timed_write(self, iid: int, data: bytes) -> bytes | PDUStatus:
        """Run the HAP timed write procedure for one characteristic.

        The value (with its TTL) is staged with CHAR_TIMED_WRITE and then
        committed with CHAR_EXEC_WRITE. The session lock is held across both
        requests so nothing else on this session can run between them, and the
        execute is only sent if the accessory accepted the staged value.
        """
        async with self.lock:
            response = await self._post_bytes_locked(encode_pdu(OpCode.CHAR_TIMED_WRITE, 0, iid, data))
            _, result = decode_pdu(0, response)
            if isinstance(result, PDUStatus):
                return result

            if self.coap_ctx is None:
                # the prepare response ended the session (e.g. a 404)
                raise AccessoryDisconnectedError("Session ended during timed write")

            response = await self._post_bytes_locked(encode_pdu(OpCode.CHAR_EXEC_WRITE, 0, iid, b""))
            _, result = decode_pdu(0, response)
            return result

''',
    ),
    (
        'add the TTL to tw characteristic payloads',
        r'''            # encode into TLV
            value_tlv = TLV.encode_list([(HAP_TLV.kTLVHAPParamValue, value)])
''',
        r'''            # encode into TLV
            params = [(HAP_TLV.kTLVHAPParamValue, value)]
            if characteristic.requires_hap_characteristic_timed_write_procedure:
                # the staged value is discarded if not executed within the TTL
                params.append((HAP_TLV.kTLVHAPParamTTL, TIMED_WRITE_TTL))
            value_tlv = TLV.encode_list(params)
''',
    ),
    (
        'send tw characteristics with the timed write procedure',
        r'''    async def write_characteristics(self, ids_values: list[tuple[int, int, Any]]):
        tlv_values = self._write_characteristics_enter(ids_values)

        # batch write
        pdu_results = await self.enc_ctx.post_all(
            OpCode.CHAR_WRITE,
            [int(aid_iid_value[1]) for aid_iid_value in ids_values],
            tlv_values,
        )

        return self._write_characteristics_exit(ids_values, pdu_results)

''',
        r'''    async def write_characteristics(self, ids_values: list[tuple[int, int, Any]]):
        ids_values = list(ids_values)
        tlv_values = self._write_characteristics_enter(ids_values)
        pdu_results: list[bytes | PDUStatus] = []

        # Characteristics with the "tw" permission reject a plain write and must
        # use the timed write procedure. Everything else is still sent as a
        # batch, and the original order of the writes is kept.
        batch: list[int] = []

        async def flush_batch() -> None:
            if batch:
                pdu_results.extend(
                    await self.enc_ctx.post_all(
                        OpCode.CHAR_WRITE,
                        [int(ids_values[idx][1]) for idx in batch],
                        [tlv_values[idx] for idx in batch],
                    )
                )
                batch.clear()

        for idx, (aid, iid, _) in enumerate(ids_values):
            characteristic = self.info.find_characteristic_by_aid_iid(int(aid), int(iid))
            if not characteristic.requires_hap_characteristic_timed_write_procedure:
                batch.append(idx)
                continue

            await flush_batch()
            logger.debug("Using timed write for aid %d iid %d", int(aid), int(iid))
            pdu_results.append(await self.enc_ctx.post_timed_write(int(iid), tlv_values[idx]))

        await flush_batch()

        return self._write_characteristics_exit(ids_values, pdu_results)

''',
    ),
]


def locate() -> tuple[Path, str]:
    spec = importlib.util.find_spec("aiohomekit")
    if spec is None or not spec.origin:
        sys.exit(
            "aiohomekit is not importable by this interpreter.\n"
            "Run this inside the Home Assistant container."
        )
    pkg = Path(spec.origin).parent
    target = pkg / "controller" / "coap" / "connection.py"
    if not target.exists():
        sys.exit(f"Expected file not found: {target}")
    try:
        from importlib.metadata import version

        ver = version("aiohomekit")
    except Exception:
        ver = "unknown"
    return target, ver


def status_of(text: str) -> str:
    if MARKER in text:
        return "PATCHED"
    if OLD_MARKER in text:
        return "patched with an older version of this fix"
    return "unpatched"


def apply_edits(text: str, ver: str) -> str:
    for desc, old, new in EDITS:
        count = text.count(old)
        if count != 1:
            sys.exit(
                f"\nABORTED: '{desc}' matched {count} times, expected exactly 1.\n"
                f"This aiohomekit version ({ver}) differs from {TESTED_VERSION}. "
                "Nothing was changed."
            )
        text = text.replace(old, new)
        print(f"  ok  {desc}")
    return text


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--revert", action="store_true", help="restore the .orig backup")
    ap.add_argument("--check", action="store_true", help="report status and exit")
    ap.add_argument("--file", type=Path, help=argparse.SUPPRESS)  # for testing
    args = ap.parse_args()

    if args.file:
        target, ver = args.file, TESTED_VERSION
    else:
        target, ver = locate()
    backup = target.with_name(target.name + ".orig")
    text = target.read_text()
    status = status_of(text)

    print(f"aiohomekit {ver}")
    print(f"target     {target}")
    print(f"status     {status}")
    print(f"backup     {'present' if backup.exists() else 'none'}")

    if args.check:
        return

    if args.revert:
        if not backup.exists():
            sys.exit("\nNo backup to restore.")
        shutil.copy2(backup, target)
        backup.unlink()
        print("\nReverted. Restart Home Assistant.")
        return

    if status == "PATCHED":
        print("\nAlready patched, nothing to do.")
        return

    base = text
    if status != "unpatched":
        # an older version of this fix: start again from the untouched original
        if not backup.exists() or OLD_MARKER in backup.read_text():
            sys.exit(
                "\nABORTED: an older version of this fix is installed and there is no clean\n"
                "backup to start from. Update or reinstall Home Assistant to restore\n"
                "aiohomekit, then run this again."
            )
        print("\nReplacing the older version of this fix.")
        base = backup.read_text()

    if ver != TESTED_VERSION:
        print(f"\nNOTE: this was written against {TESTED_VERSION}. Proceeding only")
        print("because the exact code being replaced still matches.")

    new = apply_edits(base, ver)

    # refuse to install a file that does not compile
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as fh:
        fh.write(new)
        tmp = fh.name
    try:
        py_compile.compile(tmp, doraise=True)
    except py_compile.PyCompileError as exc:
        sys.exit(f"\nABORTED: patched file does not compile.\n{exc}")
    finally:
        Path(tmp).unlink(missing_ok=True)

    if not backup.exists():
        shutil.copy2(target, backup)
        print(f"\nbackup written to {backup.name}")
    target.write_text(new)
    print("\nPatched successfully. Restart Home Assistant to load it.")


if __name__ == "__main__":
    main()
