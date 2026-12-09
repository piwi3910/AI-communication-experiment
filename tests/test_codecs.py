"""Arm C's fixed codecs: lossless round trips, framing, golden byte counts, hostile input."""

import random
from typing import Any

import pytest
import zstandard

from ace.codecs.fixed import CodecError, FixedCodec, decode, header_bytes
from ace.tasks import RecordGenerator, ReferentialGenerator

CODECS = [FixedCodec(c, z) for c in ("json", "msgpack", "cbor") for z in (False, True)]


def _value(rng: random.Random, depth: int = 0) -> Any:
    kind = rng.randrange(7 if depth < 3 else 5)
    match kind:
        case 0:
            return rng.randint(-(2**40), 2**40)
        case 1:
            return rng.choice([True, False, None])
        case 2:
            return "".join(rng.choice("abcxyz éü€😀 ") for _ in range(rng.randrange(12)))
        case 3:
            return rng.uniform(-1e6, 1e6)
        case 4:
            return rng.randint(0, 255)
        case 5:
            return [_value(rng, depth + 1) for _ in range(rng.randrange(5))]
        case _:
            return _payload(rng, depth + 1)


def _payload(rng: random.Random, depth: int = 0) -> dict[str, Any]:
    return {f"k{rng.randrange(1000)}": _value(rng, depth) for _ in range(rng.randrange(6))}


@pytest.mark.parametrize("codec", CODECS, ids=lambda c: c.name)
def test_every_codec_round_trips_losslessly(codec: FixedCodec) -> None:
    rng = random.Random(f"roundtrip:{codec.name}")
    for _ in range(500):
        payload = _payload(rng)
        assert decode(codec.encode(payload)) == payload


@pytest.mark.parametrize("codec", CODECS, ids=lambda c: c.name)
def test_task_payloads_round_trip(codec: FixedCodec) -> None:
    for seed in range(50):
        for p in (
            ReferentialGenerator().generate(seed).sender_view,
            RecordGenerator().generate(seed).answer["record"],
        ):
            assert decode(codec.encode(p)) == p


@pytest.mark.parametrize("codec", CODECS, ids=lambda c: c.name)
def test_wire_bytes_include_the_frame_header(codec: FixedCodec) -> None:
    payload = RecordGenerator().generate(1).answer["record"]
    frame = codec.encode(payload)
    assert frame[0] == 1 and header_bytes(frame) >= 4
    body = frame[header_bytes(frame) :]
    expected = codec.serialize(payload)
    if codec.zstd:
        expected = zstandard.ZstdCompressor(level=codec.level, write_checksum=False).compress(
            expected
        )
    assert body == expected
    assert len(frame) == header_bytes(frame) + len(body)


# Wire bytes per codec for a fixed referential target and a fixed record. Changing a
# codec, its options or the frame format changes these on purpose, never by accident.
GOLDEN = {
    "json": (72, 148),
    "json+zstd": (69, 130),
    "msgpack": (56, 112),
    "msgpack+zstd": (65, 121),
    "cbor": (56, 112),
    "cbor+zstd": (62, 115),
}


@pytest.mark.parametrize("codec", CODECS, ids=lambda c: c.name)
def test_byte_counts_match_golden_fixtures(codec: FixedCodec) -> None:
    target = ReferentialGenerator().generate(1).sender_view["target"]
    record = RecordGenerator().generate(1).answer["record"]
    assert (len(codec.encode(target)), len(codec.encode(record))) == GOLDEN[codec.name]


@pytest.mark.parametrize(
    "frame",
    [
        b"",
        b"\x02\x01\x00\x01{",  # unknown frame version
        b"\x01\x09\x00\x01{",  # unknown codec
        b"\x01\x01\x02\x02{}",  # unknown flag
        b"\x01\x01\x00\x05{}",  # length does not match
        b"\x01\x01\x00\x02{x",  # malformed JSON
        b"\x01\x02\x01\x03abc",  # not zstd
        b"\x01\x01\x00\xff\xff\xff\xff\xff\xff",  # runaway length varint
    ],
)
def test_malformed_frames_are_rejected(frame: bytes) -> None:
    with pytest.raises(CodecError):
        decode(frame)


def test_a_decompression_bomb_is_rejected() -> None:
    bomb = zstandard.ZstdCompressor(level=1).compress(b"[" + b"0," * (4 << 20) + b"0]")
    body = bomb
    length = len(body)
    varint = bytearray()
    while True:
        varint.append((length & 0x7F) | (0x80 if length >> 7 else 0))
        length >>= 7
        if not length:
            break
    with pytest.raises(CodecError):
        decode(bytes([1, 1, 1]) + bytes(varint) + body)


def test_unsupported_payloads_are_refused() -> None:
    with pytest.raises(CodecError):
        FixedCodec("json").encode({1: "int key"})
    with pytest.raises(CodecError):
        FixedCodec("cbor").encode({"x": b"bytes"})
