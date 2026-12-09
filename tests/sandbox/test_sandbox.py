"""The codec sandbox: what agent code can and cannot do inside it."""

import base64
import time
from pathlib import Path

import pytest

from ace.codecs.runner import CodecRunner
from ace.sandbox import Limits, SandboxPool
from ace.tasks import RecordGenerator, ReferentialGenerator

REFERENCE = (Path(__file__).parents[2] / "src/ace/codecs/reference_codec.py").read_text()
WIDE = Limits(extra_imports=("os", "socket", "subprocess", "time", "sys"))


def codec(body: str) -> str:
    return f"ABI_VERSION = 1\n{body}\ndef decode(data):\n    return {{}}\n"


def encode_once(pool: SandboxPool, source: str, limits: Limits | None = None) -> dict:  # type: ignore[type-arg]
    result = pool.run(source, [{"op": "encode", "payload": {"x": 1}}], limits)
    assert result.ok, (result.error, result.message)
    (r,) = result.results
    return r  # type: ignore[no-any-return]


def test_the_reference_codec_round_trips_task_payloads_in_the_sandbox(pool: SandboxPool) -> None:
    payloads = [ReferentialGenerator().generate(s).sender_view for s in range(20)]
    payloads += [RecordGenerator().generate(s).answer for s in range(20)]
    report = CodecRunner(pool).round_trip(REFERENCE, payloads)
    assert report.passed, [c for c in report.cases if not c.ok]
    assert report.fuel_used and report.fuel_used > 0


@pytest.mark.parametrize(
    "attempt",
    [
        "import socket\n    socket.create_connection(('192.168.10.125', 80), timeout=1)",
        "import socket\n    s = socket.socket(); s.connect(('1.1.1.1', 443))",
        # io.open, not the builtin: the guard removes open(), so only WASI stops these
        "import io\n    return io.open('/etc/passwd', 'rb').read()",
        "import io\n    return io.open('/Users', 'rb').read()",
        "import os\n    os.listdir('/Users')",
        "import io\n    io.open('/lib/python3.13/json/__init__.py', 'a').write('x')",
        "import io\n    io.open('/tmp/leak', 'w').write('x')",
        "import io\n    io.open('leak', 'w').write('x')",
        "import subprocess\n    subprocess.run(['ls'])",
        "import os\n    os.system('ls')",
        "import os\n    return os.environ.get('FASTLLM_API_KEY', '').encode()",
    ],
)
def test_network_filesystem_subprocess_and_secrets_are_out_of_reach(
    pool: SandboxPool, attempt: str
) -> None:
    source = f"def encode(payload):\n    {attempt}\n    return b'escaped'\n"
    r = encode_once(pool, "ABI_VERSION = 1\n" + source + "def decode(d):\n    return {}\n", WIDE)
    assert r.get("data") != base64.b64encode(b"escaped").decode()
    if r["ok"]:  # reading the environment "works" but finds nothing
        assert base64.b64decode(r["data"]) == b""
    else:
        assert r["error"] == "E_ENCODE"


def test_no_state_survives_between_calls(pool: SandboxPool) -> None:
    source = codec(
        "import json\nSEEN = []\ndef encode(payload):\n"
        "    SEEN.append(1)\n    return json.dumps(len(SEEN)).encode()"
    )
    first = encode_once(pool, source)
    second = encode_once(pool, source)
    assert base64.b64decode(first["data"]) == base64.b64decode(second["data"]) == b"1"


def test_an_infinite_loop_runs_out_of_fuel_deterministically(pool: SandboxPool) -> None:
    source = codec("def encode(payload):\n    while True:\n        pass")
    limits = Limits(fuel=3_000_000_000)
    a = pool.run(source, [{"op": "encode", "payload": {}}], limits)
    b = pool.run(source, [{"op": "encode", "payload": {}}], limits)
    assert a.error == b.error == "E_FUEL"
    assert a.fuel_used == b.fuel_used == 3_000_000_000


def test_fuel_use_is_deterministic(pool: SandboxPool) -> None:
    runs = [
        pool.run(REFERENCE, [{"op": "encode", "payload": {"a": [1, 2.5, "x"]}}]) for _ in range(3)
    ]
    assert len({r.fuel_used for r in runs}) == 1


def test_a_blocked_codec_hits_the_wall_clock_backstop(pool: SandboxPool) -> None:
    source = codec("import time\ndef encode(payload):\n    time.sleep(60)\n    return b''")
    before = pool.timeouts
    started = time.perf_counter()
    r = pool.run(
        source, [{"op": "encode", "payload": {}}], Limits(wall_seconds=2, extra_imports=("time",))
    )
    assert r.error == "E_TIMEOUT" and "wall-clock" in r.message
    assert pool.timeouts == before + 1
    assert time.perf_counter() - started < 10
    assert encode_once(pool, REFERENCE)["ok"]  # the pool recovers with a fresh worker


def test_oversized_messages_and_output_are_rejected(pool: SandboxPool) -> None:
    big = encode_once(pool, codec("def encode(payload):\n    return b'x' * (1 << 20)"))
    assert (big["ok"], big["error"]) == (False, "E_TOO_LARGE")
    flood = pool.run(
        codec("def encode(payload):\n    return b'x' * 1000"),
        [{"op": "encode", "payload": {}}] * 400,
        Limits(output_bytes=64 << 10),
    )
    assert flood.error == "E_TOO_LARGE"


def test_a_decompression_bomb_is_rejected(pool: SandboxPool) -> None:
    source = (
        "ABI_VERSION = 1\ndef encode(payload):\n    return b'z'\n"
        "def decode(data):\n    n = int.from_bytes(data, 'big')\n"
        "    return {'k': 'A' * n}\n"
    )
    for n in (1 << 20, 1 << 30):  # 1 MiB: over the payload limit; 1 GiB: over memory
        data = base64.b64encode(n.to_bytes(4, "big")).decode()
        r = pool.run(source, [{"op": "decode", "data": data}])
        failed = r.error or r.results[0]["error"]
        assert failed in ("E_TOO_LARGE", "E_MEMORY"), (n, r)


def test_malformed_input_is_rejected_not_trusted(pool: SandboxPool) -> None:
    for junk in (b"", b"\x07\xff\xff\xff\xff\xff", b"\x05\x05ab", b"\x09", b"\x07\x00extra"):
        r = pool.run(REFERENCE, [{"op": "decode", "data": base64.b64encode(junk).decode()}])
        assert r.ok and r.results[0]["error"] == "E_DECODE", junk


def test_wrong_types_are_reported(pool: SandboxPool) -> None:
    r = encode_once(pool, codec("def encode(payload):\n    return 'not bytes'"))
    assert r["error"] == "E_TYPE"


def test_source_that_fails_validation_never_reaches_the_sandbox() -> None:
    class Refusing(SandboxPool):
        def __init__(self) -> None:
            pass

        def run(self, *a, **k):  # type: ignore[no-untyped-def]
            raise AssertionError("validation failures must not reach the sandbox")

    runner = CodecRunner(Refusing())
    result = runner.call("import os\nABI_VERSION = 1\n", [{"op": "encode", "payload": {}}])
    assert result.error == "E_VALIDATION" and "os" in result.message


def test_round_trip_failures_say_why(pool: SandboxPool) -> None:
    lossy = codec("import json\ndef encode(payload):\n    return b'{}'")
    lossy = lossy.replace("    return {}\n", "    return json.loads(data)\n")
    broken = codec("def encode(payload):\n    raise ValueError('no room for ' + str(len(payload)))")
    runner = CodecRunner(pool)
    (case,) = runner.round_trip(lossy, [{"k": 1}]).cases
    assert (case.error, case.message) == ("E_ROUNDTRIP", "payload.k is missing after decode")
    (case,) = runner.round_trip(broken, [{"k": 1}]).cases
    assert case.error == "E_ENCODE" and "no room for 1" in case.message
