"""Reference codec (ABI version 1): compact tagged binary for JSON-like payloads.

Lossless for every payload the ABI allows. Each value is one tag byte, then:

    0 null, 1 false, 2 true                    nothing
    3 int                                      zigzag LEB128 varint (any size)
    4 float                                    8 bytes, IEEE 754 big-endian
    5 str                                      varint byte length, UTF-8 bytes
    6 list                                     varint count, then each value
    7 dict                                     varint count, then key (varint length,
                                               UTF-8) and value, keys sorted

This file is both a Python module (for fast native tests) and the exact source
that runs in the sandbox, so it uses only the ABI's allowed imports.
"""

import struct

ABI_VERSION = 1


def _varint(n: int, out: bytearray) -> None:
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return


def _read_varint(data: bytes, i: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        if i >= len(data):
            raise ValueError("truncated varint")
        byte = data[i]
        i += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, i
        shift += 7
        if shift > 7 * 64:
            raise ValueError("varint too long")


def _put(value: object, out: bytearray) -> None:
    if value is None:
        out.append(0)
    elif value is False:
        out.append(1)
    elif value is True:
        out.append(2)
    elif isinstance(value, int):
        out.append(3)
        _varint(value * 2 if value >= 0 else -value * 2 - 1, out)
    elif isinstance(value, float):
        out.append(4)
        out.extend(struct.pack(">d", value))
    elif isinstance(value, str):
        raw = value.encode("utf-8")
        out.append(5)
        _varint(len(raw), out)
        out.extend(raw)
    elif isinstance(value, list):
        out.append(6)
        _varint(len(value), out)
        for item in value:
            _put(item, out)
    elif isinstance(value, dict):
        out.append(7)
        _varint(len(value), out)
        for key in sorted(value):
            if not isinstance(key, str):
                raise TypeError("keys must be strings")
            raw = key.encode("utf-8")
            _varint(len(raw), out)
            out.extend(raw)
            _put(value[key], out)
    else:
        raise TypeError(f"unsupported value {value!r:.40}")


def _get(data: bytes, i: int, depth: int) -> tuple[object, int]:
    if depth > 64:
        raise ValueError("nesting too deep")
    if i >= len(data):
        raise ValueError("truncated value")
    tag = data[i]
    i += 1
    if tag == 0:
        return None, i
    if tag == 1:
        return False, i
    if tag == 2:
        return True, i
    if tag == 3:
        z, i = _read_varint(data, i)
        return (z >> 1) if not z & 1 else -((z + 1) >> 1), i
    if tag == 4:
        if i + 8 > len(data):
            raise ValueError("truncated float")
        return struct.unpack(">d", bytes(data[i : i + 8]))[0], i + 8
    if tag == 5:
        n, i = _read_varint(data, i)
        if i + n > len(data):
            raise ValueError("truncated string")
        return bytes(data[i : i + n]).decode("utf-8"), i + n
    if tag == 6:
        n, i = _read_varint(data, i)
        if n > len(data) - i:
            raise ValueError("list longer than the message")
        items: list[object] = []
        for _ in range(n):
            item, i = _get(data, i, depth + 1)
            items.append(item)
        return items, i
    if tag == 7:
        n, i = _read_varint(data, i)
        if n > len(data) - i:
            raise ValueError("dict longer than the message")
        obj: dict[str, object] = {}
        for _ in range(n):
            k, i = _read_varint(data, i)
            if i + k > len(data):
                raise ValueError("truncated key")
            key = bytes(data[i : i + k]).decode("utf-8")
            i += k
            obj[key], i = _get(data, i, depth + 1)
        return obj, i
    raise ValueError(f"unknown tag {tag}")


def encode(payload: dict[str, object]) -> bytes:
    out = bytearray()
    _put(payload, out)
    return bytes(out)


def decode(data: bytes) -> dict[str, object]:
    value, end = _get(data, 0, 0)
    if end != len(data):
        raise ValueError("trailing bytes")
    if not isinstance(value, dict):
        raise ValueError("a message decodes to an object")
    return value
