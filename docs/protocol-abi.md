# Protocol ABI (version 1)

How an agent-written codec plugs into the platform. A codec is the executable part of a protocol version: it turns a semantic payload into bytes for the wire, and back. The platform calls a codec only through `ace.codecs.runner.CodecRunner`, which validates the source and then runs it inside the sandbox (ACE-ADR-6).

## The codec

A codec is one Python source file, UTF-8, at most 64 KiB. At top level it defines:

| Name            | Required                  | Meaning                                  |
| --------------- | ------------------------- | ---------------------------------------- |
| `ABI_VERSION`   | yes                       | The integer `1`.                         |
| `encode`        | yes                       | Payload to message bytes.                |
| `decode`        | yes                       | Message bytes to payload.                |
| `STATEFUL`      | no (default `False`)      | `True` declares a stateful codec.        |
| `initial_state` | when `STATEFUL` is `True` | Returns the state both sides start from. |

Stateless entry points:

```python
def encode(payload: dict) -> bytes: ...
def decode(data: bytes) -> dict: ...
```

Stateful entry points:

```python
def initial_state() -> object: ...
def encode(payload: dict, state: object) -> tuple[bytes, object]: ...
def decode(data: bytes, state: object) -> tuple[dict, object]: ...
```

`ace/codecs/reference_codec.py` is the reference codec: stateless, lossless, a compact tagged binary encoding of JSON values.

## Types

- **Payload.** A JSON object: string keys, and values that are null, booleans, integers, finite floats, strings, lists or objects. Two payloads are equal when their canonical serializations are equal.
- **Canonical serialization.** JSON with keys sorted, no whitespace (`,` and `:` separators), UTF-8 without escaping, and no NaN or infinity. It defines payload equality, the raw byte count of a payload, and the size limits below.
- **Message.** `bytes` (a `bytearray` is accepted). It is the codec's body only: the platform adds its own frame (protocol version, length) around it, and counts that frame in wire bytes.
- **State.** Any JSON value, used only by stateful codecs.

## Limits

| Limit                        | Default                            | Error on breach |
| ---------------------------- | ---------------------------------- | --------------- |
| Source size                  | 64 KiB                             | `E_VALIDATION`  |
| Message size                 | 16 KiB                             | `E_TOO_LARGE`   |
| Decoded payload, canonical   | 64 KiB                             | `E_TOO_LARGE`   |
| State, canonical             | 64 KiB                             | `E_TOO_LARGE`   |
| Output read back from a call | 4 MiB                              | `E_TOO_LARGE`   |
| Memory per call              | 128 MiB                            | `E_MEMORY`      |
| CPU per call                 | 6·10⁹ wasm fuel, start-up included | `E_FUEL`        |
| Wall-clock backstop per call | 10 s                               | `E_TIMEOUT`     |

Fuel is deterministic: the same codec on the same input uses the same fuel and fails the same way on every run. Interpreter start-up costs about 1·10⁹ fuel. The wall-clock backstop exists only for code blocked outside the interpreter, which burns no fuel. It is not deterministic, so every timeout is recorded (see [limitations](limitations.md)).

## What a codec may use

- **Imports.** Only these pure standard-library modules: `array`, `base64`, `binascii`, `bisect`, `codecs`, `collections`, `dataclasses`, `enum`, `functools`, `hashlib`, `heapq`, `io`, `itertools`, `json`, `math`, `operator`, `re`, `string`, `struct`, `typing`, `unicodedata`.
  - The runtime has no `zlib`, `lzma` or `bz2`, so a codec that compresses implements its own scheme.
  - Third-party packages and C extensions cannot load.
- **Forbidden builtins:** `open`, `exec`, `eval`, `compile`, `input`, `breakpoint`, `help`, `globals`, `locals`, `vars`, `exit`, `quit`, `__import__` and `memoryview`. Dunder attributes and names (`x.__class__`, `__builtins__`) are also forbidden.
- **Determinism.** A codec must be a pure function of its inputs (and its state). Time and randomness are not importable. `test_protocol` encodes every public case twice and fails a codec whose two encodings differ (`E_NONDETERMINISTIC`).
- **Printing.** Anything a codec prints is discarded.

The sandbox enforces all of this regardless of validation. Each call starts a fresh interpreter. It has no network, no host filesystem (the standard library is mounted read-only), no environment but fixed interpreter settings, and no subprocesses. Nothing survives from one call to the next.

## Error semantics

Each call returns per-operation outcomes. An operation either succeeds or fails with one code. When the whole call fails (validation, load, fuel, memory, timeout), every operation in it fails with that code.

| Code                 | Meaning                                                          |
| -------------------- | ---------------------------------------------------------------- |
| `E_VALIDATION`       | The source failed static validation and never ran.               |
| `E_LOAD`             | The codec raised while loading (including a disallowed import).  |
| `E_ABI`              | A required entry point or `ABI_VERSION = 1` is missing.          |
| `E_ENCODE`           | `encode` raised.                                                 |
| `E_DECODE`           | `decode` raised; malformed input must raise, not be guessed at.  |
| `E_TYPE`             | An entry point returned the wrong type.                          |
| `E_TOO_LARGE`        | A message, payload, state or the call's output exceeded a limit. |
| `E_MEMORY`           | The memory limit was reached.                                    |
| `E_FUEL`             | The CPU budget ran out. Deterministic.                           |
| `E_TIMEOUT`          | The wall-clock backstop fired. Not deterministic.                |
| `E_ROUNDTRIP`        | `decode(encode(x))` did not equal `x` (lossless modes).          |
| `E_NONDETERMINISTIC` | The same payload encoded to different bytes.                     |
| `E_REQUEST`, `E_OP`  | The platform sent a malformed request; a platform bug.           |
| `E_INTERNAL`         | The sandbox itself failed; a platform bug.                       |

A codec that fails validation, or fails `test_protocol` in a way that suggests it is unsafe (`E_TIMEOUT`, `E_MEMORY`), is quarantined with the reason and never activated.

## Version identifiers

- **ABI version.** `ABI_VERSION`, currently 1. A change to this document that existing codecs would break bumps it.
- **Protocol version.** A protocol version is identified by the SHA-256 of the canonical JSON of its ABI version, source, schema and dictionary. A change to any of them is a new version with the old one as its parent (see the protocol registry).

## Lossless and lossy modes

In lossless mode, `test_protocol` requires `decode(encode(x)) == x` for every public case. Lossy semantic codecs, which keep only what the task needs, are a separate experimental mode. They are scored by task success, not by round trips, and are never compared with lossless arms as if they were the same thing.

## Stateful codecs

A stateful codec carries state across the messages of one conversation, such as a growing dictionary.

- **Bounded state.** State is a JSON value of at most 64 KiB canonical. Larger state fails the operation with `E_TOO_LARGE`.
- **Reset.** A conversation is one sender and receiver pair's session: every episode of that pair within one seed of a run, so a codec can learn from earlier messages. Each session starts from `initial_state()`. The canonical bytes of the initial state, plus any dictionary artifact, count as dictionary bytes. They are charged once per session, to its first message, so totals are exact (`ace.codecs.session`).
- **Synchronization.** The platform holds both sides' state, not the codec. A message is encoded with the sender's state and decoded with the receiver's. Both states then advance to what the calls returned. The two states must be equal after every message. If they differ, the conversation fails with `E_ROUNDTRIP` and the codec is not lossless.
- **Replay.** A conversation can be replayed exactly from `initial_state()` and its message sequence, because codecs are deterministic. The platform stores both, so any state can be reconstructed and audited.
- **Accounting.** State never travels outside messages. Any state the receiver needs must be derivable from the initial state and the messages, both of which are counted. There is no side channel for state.
