"""Local Tuya Beacon codec for the lamp used by the browser panel."""

from __future__ import annotations

import struct
import uuid


LOCAL_NAME = "3CNOxDuB"
MAX_COUNTER = 0xFFFFFF
_LOCAL_NAME_BYTES = LOCAL_NAME.encode("ascii")
_MAC = bytes.fromhex("DC234EC43B81")
_MASK = 0xFFFFFFFF
_DELTA = 0x9E3779B9
_KEY_CHECKS = (
    bytes.fromhex("1EFF07D004DC234EC43B81000000310317DF41070665B983442A6424B5E34D"),
    bytes.fromhex("1EFF07D004DC234EC43B81000001D698532851757D3F6962F6205D36DB36BC"),
)


def _is_key(key: object) -> bool:
    return isinstance(key, (bytes, bytearray)) and len(key) == 16


def key_bytes(text: str) -> bytearray:
    if not isinstance(text, str):
        raise ValueError("Ключ должен быть текстом.")
    try:
        key = bytearray(text, "utf-8")
    except UnicodeEncodeError:
        # Match TextEncoder's treatment of unpaired JSON surrogates.
        text = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
        key = bytearray(text, "utf-8")
    if not _is_key(key):
        key[:] = b"\0" * len(key)
        raise ValueError("Ключ должен занимать ровно 16 байт UTF-8.")
    return key


def _crc8(data: bytes | bytearray) -> int:
    value = 0
    for byte in data:
        value ^= byte
        for _ in range(8):
            value = ((value << 1) ^ (7 if value & 128 else 0)) & 255
    return value


_MAC_CRC = _crc8(_MAC)


def _mix(z: int, y: int, total: int, word: int) -> int:
    return ((((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4))) ^ ((total ^ y) + (word ^ z))) & _MASK


def _cipher(block: bytes | bytearray, key: bytes | bytearray, decrypt=False) -> bytearray:
    words = list(struct.unpack(">4I", block))
    keys = list(struct.unpack(">4I", key))
    try:
        if decrypt:
            total = (19 * _DELTA) & _MASK
            y = words[0]
            for _ in range(19):
                e = (total >> 2) & 3
                for position in range(3, 0, -1):
                    delta = _mix(words[position - 1], y, total, keys[(position & 3) ^ e])
                    words[position] = (words[position] - delta) & _MASK
                    y = words[position]
                words[0] = (words[0] - _mix(words[3], y, total, keys[e])) & _MASK
                y = words[0]
                total = (total - _DELTA) & _MASK
        else:
            total = 0
            z = words[3]
            for _ in range(19):
                total = (total + _DELTA) & _MASK
                e = (total >> 2) & 3
                for position in range(3):
                    delta = _mix(z, words[position + 1], total, keys[(position & 3) ^ e])
                    words[position] = (words[position] + delta) & _MASK
                    z = words[position]
                words[3] = (words[3] + _mix(z, words[0], total, keys[3 ^ e])) & _MASK
                z = words[3]
        result = bytearray(16)
        struct.pack_into(">4I", result, 0, *words)
        return result
    finally:
        words[:] = [0] * 4
        keys[:] = [0] * 4


def _ad_fields(raw: bytes | bytearray):
    offset = 0
    while offset < len(raw):
        length = raw[offset]
        if not length:
            if any(raw[offset:]):
                raise ValueError("Некорректное завершение BLE-пакета.")
            return
        end = offset + length + 1
        if end > len(raw):
            raise ValueError("Неполное поле BLE-пакета.")
        yield raw[offset + 1], raw[offset + 2:end]
        offset = end


def _is_lamp_field(field_type: int, data: bytes | bytearray) -> bool:
    return field_type == 0xFF and len(data) == 29 and data[:2] == b"\x07\xd0"


def _read_lamp_report(data: bytes | bytearray, key: bytes | bytearray) -> tuple[int, int | None] | None:
    if data[2] & 63 != 4 or data[3:9] != _MAC:
        return None
    plain = _cipher(data[13:], key, decrypt=True)
    try:
        if (
            data[9:13] != plain[:4]
            or plain[15] & 128
            or _crc8(plain[:14]) != plain[14]
        ):
            return None
        subtype = plain[4]
        if subtype == 0x00:
            return subtype, int.from_bytes(plain[5:8], "big")
        if subtype == 0x02:
            return subtype, None
        return None
    finally:
        plain[:] = b"\0" * 16


def _matches_key_packet(raw: bytes, key: bytes | bytearray) -> bool:
    fields = [data for field_type, data in _ad_fields(raw) if _is_lamp_field(field_type, data)]
    return len(fields) == 1 and _read_lamp_report(fields[0], key) == (0x02, None)


def verify_key(key: bytes | bytearray) -> bool:
    return _is_key(key) and all(_matches_key_packet(raw, key) for raw in _KEY_CHECKS)


def _single_data_point(plain: bytearray) -> bool:
    identifier, kind, length = plain[5:8]
    if not identifier or not 1 <= length <= 6 or any(plain[8 + length:14]):
        return False
    if kind == 0:
        return True
    if kind == 1:
        return length == 1 and plain[8] <= 1
    if kind == 2:
        return length == 4
    return kind == 4 and length == 1


def _read_controller_number(ciphertext: bytes | bytearray, key: bytes | bytearray) -> int | None:
    # The 128-bit service UUID is already in ciphertext byte order on the air.
    plain = _cipher(ciphertext, key, decrypt=True)
    try:
        if (
            plain[0] != 0x07
            or plain[1] != _MAC_CRC
            or plain[15] != 0
            or _crc8(plain[1:14]) != plain[14]
            or not _single_data_point(plain)
        ):
            return None
        return int.from_bytes(plain[2:5], "big") or None
    finally:
        plain[:] = b"\0" * 16


def read_air_report(raw: bytes | bytearray, key: bytes | bytearray) -> tuple[int | None, str] | None:
    if not _is_key(key) or not isinstance(raw, (bytes, bytearray)) or len(raw) > 31:
        return None
    lamp_data = local_name = ciphertext = None
    try:
        for field_type, data in _ad_fields(raw):
            if _is_lamp_field(field_type, data):
                if lamp_data is not None:
                    return None
                lamp_data = data
            elif field_type in (0x08, 0x09):
                if local_name is not None or field_type != 0x09:
                    return None
                local_name = data
            elif field_type in (0x06, 0x07):
                if ciphertext is not None or len(data) != 16:
                    return None
                ciphertext = data
    except ValueError:
        return None
    if lamp_data is not None:
        report = _read_lamp_report(lamp_data, key)
        return (report[1], "lamp") if report is not None else None
    if ciphertext is None or local_name != _LOCAL_NAME_BYTES:
        return None
    number = _read_controller_number(ciphertext, key)
    return (number, "controller") if number is not None else None


def _downlink_uuid(key: bytes | bytearray, number: int, command: int, params: bytes) -> str:
    if not _is_key(key):
        raise ValueError("Для команды нужен ключ из 16 байт.")
    if type(number) is not int or not 1 <= number <= MAX_COUNTER:
        raise ValueError("Номер команды должен быть целым числом от 1 до 16777215.")
    plain = bytearray(16)
    try:
        plain[:2] = bytes((command, _MAC_CRC))
        plain[2:5] = number.to_bytes(3, "big")
        plain[5:5 + len(params)] = params
        plain[14] = _crc8(plain[1:14])
        ciphertext = _cipher(plain, key)
        try:
            ciphertext.reverse()
            return str(uuid.UUID(bytes=bytes(ciphertext))).upper()
        finally:
            ciphertext[:] = b"\0" * 16
    finally:
        plain[:] = b"\0" * 16


def build_counter_ping(key: bytes | bytearray, number: int) -> str:
    return _downlink_uuid(key, number, 0x03, b"\x02")


def build_frame(key: bytes | bytearray, number: int, kind: str, percent: int | None = None) -> str:
    if kind in ("on", "off"):
        params = bytes((1, 1, 1, int(kind == "on")))
    elif kind == "brightness":
        if type(percent) is not int or not 1 <= percent <= 100:
            raise ValueError("Яркость должна быть целым числом от 1 до 100%.")
        params = bytes((3, 2, 4)) + (percent * 10).to_bytes(4, "big")
    else:
        raise ValueError("Неизвестная команда.")
    return _downlink_uuid(key, number, 0x07, params)


def self_test() -> bool:
    key = key_bytes("0123456789abcdef")
    packet = bytes.fromhex("1EFF07D004DC234EC43B81000004D3AFAB3B47CF7FD3018F5D07A53AE4992A")
    try:
        return (
            build_counter_ping(key, 3) == "45D42700-FBD3-7E42-6277-F01E48EE2AA9"
            and build_frame(key, 4, "on") == "41CBE141-A320-E695-A160-E57752EBF89D"
            and build_frame(key, 10031, "brightness", 50) == "BA97BF92-9F61-89E2-E34C-A4CBFDB8E6E0"
            and _matches_key_packet(packet, key)
        )
    finally:
        key[:] = b"\0" * 16
