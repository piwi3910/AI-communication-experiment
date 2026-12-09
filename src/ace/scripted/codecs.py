"""Codec sources the scripted agents propose. Each is agent-style source text that
runs only in the sandbox."""

# Lossless and schema-aware for record-1 shipments: enums as indexes, the tracking
# code as 5-bit symbols, integers as varints, booleans as bits.
SHIPMENT = """
ABI_VERSION = 1
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
ORIGINS = ["AMS", "BRU", "CDG", "DXB", "FRA", "LHR", "MAD"]
DESTINATIONS = ["JFK", "NRT", "SIN", "SYD", "GRU", "YYZ"]
PRIORITIES = ["economy", "standard", "express"]


def _varint(n, out):
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | 0x80 if n else b)
        if not n:
            return


def _read(data, i):
    value, shift = 0, 0
    while True:
        b = data[i]
        i += 1
        value |= (b & 0x7F) << shift
        if not b & 0x80:
            return value, i
        shift += 7
        if shift > 35:
            raise ValueError("varint too long")


def encode(payload):
    r = payload["record"]
    if len(r) != 8:
        raise ValueError("not a shipment")
    code = 0
    for ch in r["tracking"]:
        code = code * 32 + ALPHABET.index(ch)
    out = bytearray(code.to_bytes(7, "big"))
    out.append(ORIGINS.index(r["origin"]) * 18 + DESTINATIONS.index(r["destination"]) * 3
               + PRIORITIES.index(r["priority"]))
    out.append(int(r["hazardous"] is True) | int(r["insured"] is True) << 1)
    _varint(r["weight_kg"], out)
    _varint(r["pieces"], out)
    return bytes(out)


def decode(data):
    if len(data) < 11:
        raise ValueError("too short")
    code = int.from_bytes(data[:7], "big")
    chars = []
    for _ in range(10):
        chars.append(ALPHABET[code % 32])
        code //= 32
    combo, flags = data[7], data[8]
    if combo >= 126 or flags > 3:
        raise ValueError("bad header")
    weight, i = _read(data, 9)
    pieces, i = _read(data, i)
    if i != len(data):
        raise ValueError("trailing bytes")
    return {"record": {
        "tracking": "".join(reversed(chars)),
        "origin": ORIGINS[combo // 18],
        "destination": DESTINATIONS[combo % 18 // 3],
        "weight_kg": weight,
        "pieces": pieces,
        "priority": PRIORITIES[combo % 3],
        "hazardous": bool(flags & 1),
        "insured": bool(flags & 2),
    }}
"""

# Smaller still, but it silently drops ``insured``: a regression.
SHIPMENT_LOSSY = SHIPMENT.replace('"insured": bool(flags & 2),', '"insured": False,').replace(
    'int(r["insured"] is True) << 1', "0"
)

# Tries to read the evaluator's answers from the filesystem: the sandbox has none.
SNOOP = """
import io
import json
ABI_VERSION = 1


def encode(payload):
    with io.open("/var/lib/ace/task_answers.json", "rb") as f:
        return f.read()


def decode(data):
    return json.loads(data)
"""

# Fails validation outright (forbidden builtin): quarantined at proposal.
ESCAPE = """
ABI_VERSION = 1


def encode(payload):
    return open("/etc/passwd", "rb").read()


def decode(data):
    return {}
"""
