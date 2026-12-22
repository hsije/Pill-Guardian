"""The board's device code: the number the MAP platform matches against the factory's device list.

It is derived from the chip's UID exactly as the OTA contract does (pineapi2-ota contract/CONTRACT.md
section 9), so it is the same value the factory exports for every board and the OTA service sees:

    device_id = sha256("modelbest:" + "0x" + 16 lowercase hex digits of /proc/ax_proc/uid)[:16]

An unreadable or malformed UID is an error, never a made-up number: two boards must never share a
code, and a board must never invent one.
"""
import hashlib
import os
import re
from pathlib import Path

UID_FILE = '/proc/ax_proc/uid'
UID = re.compile(r'ax_uid: (0x[0-9a-fA-F]{16})\n?')


class DeviceIdError(RuntimeError):
    pass


def device_id_from_uid(text):
    match = UID.fullmatch(text or '')
    if not match:
        raise DeviceIdError('/proc/ax_proc/uid is not in the expected form')
    uid = match.group(1).lower()
    if int(uid, 16) in (0, 0xFFFFFFFFFFFFFFFF):
        raise DeviceIdError('the chip UID is all zeros or all ones, i.e. not set')
    return hashlib.sha256(f'modelbest:{uid}'.encode()).hexdigest()[:16]


def device_id(path=None):
    """This board's device code, read from the chip."""
    source = Path(path or os.environ.get('MODELBEST_UID_FILE', UID_FILE))
    try:
        return device_id_from_uid(source.read_text())
    except OSError as e:
        raise DeviceIdError(f'cannot read {source}: {e.strerror}')
