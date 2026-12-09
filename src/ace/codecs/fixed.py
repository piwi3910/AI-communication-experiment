"""Arm C's fixed codecs: JSON, MessagePack or CBOR, optionally zstd-compressed, framed.

Frame (version 1), all of it counted in wire bytes:

    byte 0   frame format version (1)
    byte 1   codec id: 1 json, 2 msgpack, 3 cbor
    byte 2   flags: bit 0 set when the body is zstd-compressed
    bytes 3- body length as an unsigned LEB128 varint, then the body

Encoding is canonical (sorted keys), so equal payloads give equal frames. Decoding
checks every header field, the length, and caps decompressed size, so a malformed
frame or a decompression bomb is rejected rather than trusted.
"""

import json
from dataclasses import dataclass
from typing import Any, Literal

import cbor2
import msgpack
import zstandard

FRAME_VERSION = 1
CODEC_IDS = {"json": 1, "msgpack": 2, "cbor": 3}
FLAG_ZSTD = 0x01
MAX_PAYLOAD_BYTES = 1 << 20

Codec = Literal["json", "msgpack", "cbor"]


class CodecError(ValueError):
    """A frame or payload was rejected."""


@dataclass(frozen=True)
class FixedCodec:
    codec: Codec = "msgpack"
    zstd: bool = True
    level: int = 19

    @property
    def name(self) -> str:
        return f"{self.codec}+zstd" if self.zstd else self.codec

    def serialize(self, payload: Any) -> bytes:
        canonical = _canonical(payload)
        match self.codec:
            case "json":
                return json.dumps(canonical, separators=(",", ":"), ensure_ascii=False).encode()
            case "msgpack":
                packed: bytes = msgpack.packb(canonical, use_bin_type=True)
                return packed
            case "cbor":
                return cbor2.dumps(canonical, canonical=True)

    def encode(self, payload: Any) -> bytes:
        body = self.serialize(payload)
        if len(body) > MAX_PAYLOAD_BYTES:
            raise CodecError("payload too large")
        flags = 0
        if self.zstd:
            body = zstandard.ZstdCompressor(level=self.level, write_checksum=False).compress(body)
            flags |= FLAG_ZSTD
        return bytes([FRAME_VERSION, CODEC_IDS[self.codec], flags]) + _uvarint(len(body)) + body


def header_bytes(frame: bytes) -> int:
    """Bytes of framing (version, codec, flags, length) before the body."""
    _, offset = _read_uvarint(frame, 3)
    return offset


def decode(frame: bytes) -> Any:
    if len(frame) < 4 or frame[0] != FRAME_VERSION:
        raise CodecError("unknown frame version")
    codecs = {v: k for k, v in CODEC_IDS.items()}
    if frame[1] not in codecs:
        raise CodecError("unknown codec id")
    flags = frame[2]
    if flags & ~FLAG_ZSTD:
        raise CodecError("unknown flags")
    length, offset = _read_uvarint(frame, 3)
    body = frame[offset:]
    if len(body) != length:
        raise CodecError("length does not match body")
    if flags & FLAG_ZSTD:
        try:
            body = zstandard.ZstdDecompressor().decompress(body, max_output_size=MAX_PAYLOAD_BYTES)
        except zstandard.ZstdError as e:
            raise CodecError(f"bad zstd body: {e}") from None
        if len(body) > MAX_PAYLOAD_BYTES:
            raise CodecError("decompressed payload too large")
    try:
        match codecs[frame[1]]:
            case "json":
                return json.loads(body)
            case "msgpack":
                return msgpack.unpackb(body, raw=False, strict_map_key=True)
            case "cbor":
                return cbor2.loads(body)
    except CodecError:
        raise
    except Exception as e:
        raise CodecError(f"malformed body: {type(e).__name__}") from None


def _canonical(value: Any) -> Any:
    if isinstance(value, dict):
        if not all(isinstance(k, str) for k in value):
            raise CodecError("payload keys must be strings")
        return {k: _canonical(value[k]) for k in sorted(value)}
    if isinstance(value, list | tuple):
        return [_canonical(v) for v in value]
    if value is None or isinstance(value, bool | int | float | str):
        return value
    raise CodecError(f"unsupported payload type {type(value).__name__}")


def _uvarint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _read_uvarint(data: bytes, offset: int) -> tuple[int, int]:
    value = shift = 0
    for i in range(offset, min(len(data), offset + 5)):
        value |= (data[i] & 0x7F) << shift
        if not data[i] & 0x80:
            return value, i + 1
        shift += 7
    raise CodecError("bad length")
