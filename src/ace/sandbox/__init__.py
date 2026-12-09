"""The codec sandbox: agent-written Python run in CPython on WASI under wasmtime.

Each call gets a fresh wasmtime store: a new interpreter with no state from any
earlier call or agent. The guest is granted nothing but read-only access to the
interpreter's standard library; it has no network, host filesystem, environment
beyond fixed interpreter settings, or subprocesses. CPU is bounded by fuel, which
is deterministic; memory by a store limit; output by a cap on what is read back.

Calls run in a warm pool of worker processes, each holding the compiled
interpreter. A worker that overruns the wall-clock backstop (a codec blocked in a
host call such as sleep burns no fuel) is killed and replaced, and the timeout is
recorded: wall-clock outcomes are a reproducibility limitation, fuel outcomes are
not.
"""

import contextlib
import json
import multiprocessing as mp
import os
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

from ace.sandbox.harness import GUEST
from ace.sandbox.runtime import runtime_path

ALLOWED_IMPORTS = (
    "array", "base64", "binascii", "bisect", "codecs", "collections", "dataclasses",
    "enum", "functools", "hashlib", "heapq", "io", "itertools", "json", "math",
    "operator", "re", "string", "struct", "typing", "unicodedata",
)  # fmt: skip
FORBIDDEN_BUILTINS = (
    "open", "exec", "eval", "compile", "input", "breakpoint", "help", "globals",
    "locals", "vars", "exit", "quit", "__import__", "memoryview",
)  # fmt: skip

ERROR_CODES = {
    "E_VALIDATION": "the source failed validation and never ran",
    "E_LOAD": "the codec raised while loading",
    "E_ABI": "the codec does not define the ABI's entry points",
    "E_ENCODE": "encode raised",
    "E_DECODE": "decode raised",
    "E_TYPE": "an entry point returned the wrong type",
    "E_TOO_LARGE": "a message, payload, state or the output exceeded its limit",
    "E_MEMORY": "the memory limit was reached",
    "E_FUEL": "the CPU (fuel) budget ran out: deterministic",
    "E_TIMEOUT": "the wall-clock backstop fired: not deterministic",
    "E_ROUNDTRIP": "decode(encode(x)) did not give back x",
    "E_NONDETERMINISTIC": "the same input encoded to different bytes",
    "E_REQUEST": "the request to the sandbox was malformed or too large",
    "E_OP": "an unknown operation was requested",
    "E_INTERNAL": "the sandbox itself failed",
}


@dataclass(frozen=True)
class Limits:
    fuel: int = 6_000_000_000
    """Wasm fuel per call, interpreter start-up included (about 1.5e9 with imports)."""
    memory_bytes: int = 128 << 20
    wall_seconds: float = 10.0
    output_bytes: int = 4 << 20
    max_message: int = 16 << 10
    max_payload: int = 64 << 10
    max_state: int = 64 << 10
    max_request: int = 2 << 20
    extra_imports: tuple[str, ...] = ()
    """Widens the guest's import guard. Tests use it to show that the WASI boundary
    itself blocks network, filesystem and subprocess access; never set it otherwise."""

    def guest(self) -> dict[str, Any]:
        return {
            "max_message": self.max_message,
            "max_payload": self.max_payload,
            "max_state": self.max_state,
            "max_request": self.max_request,
            "allowed_imports": [*ALLOWED_IMPORTS, *self.extra_imports],
            "forbidden_builtins": list(FORBIDDEN_BUILTINS),
        }


@dataclass
class SandboxResult:
    """``error`` is set when the whole call failed; per-operation outcomes are in
    ``results`` (each ``{"ok": true, ...}`` or ``{"ok": false, "error", "message"}``)."""

    error: str | None
    message: str = ""
    results: list[dict[str, Any]] = field(default_factory=list)
    fuel_used: int | None = None
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return self.error is None


class _Interpreter:
    """The compiled interpreter, loaded once per worker process."""

    def __init__(self) -> None:
        import wasmtime

        self.wasmtime = wasmtime
        self.root = runtime_path()
        config = wasmtime.Config()
        config.consume_fuel = True
        self.engine = wasmtime.Engine(config)
        self.module = wasmtime.Module.from_file(self.engine, str(self.root / "python.wasm"))
        self.linker = wasmtime.Linker(self.engine)
        self.linker.define_wasi()

    def run(self, source: str, ops: list[dict[str, Any]], limits: Limits) -> SandboxResult:
        wt = self.wasmtime
        request = json.dumps({"source": source, "ops": ops}).encode()
        if len(request) > limits.max_request:
            return SandboxResult("E_REQUEST", "request too large")
        out = bytearray()
        overflow = {"hit": False}

        def capture(chunk: bytes) -> None:
            if len(out) + len(chunk) > limits.output_bytes:
                overflow["hit"] = True
                return
            out.extend(chunk)

        with tempfile.TemporaryDirectory() as tmp:
            stdin = Path(tmp) / "request"
            stdin.write_bytes(request)
            wasi = wt.WasiConfig()
            # not -I: it implies -E, which would ignore PYTHONHASHSEED (the guest sees no
            # environment but the variables set here)
            wasi.argv = ["python", "-S", "-s", "-B", "-P", "-c", GUEST, json.dumps(limits.guest())]
            wasi.env = [("PYTHONHOME", "/"), ("PYTHONHASHSEED", "0"),
                        ("PYTHONDONTWRITEBYTECODE", "1")]  # fmt: skip
            wasi.preopen_dir(str(self.root / "lib"), "/lib", False)
            wasi.stdin_file = str(stdin)
            wasi.stdout_custom = capture
            wasi.stderr_custom = lambda _chunk: None
            store = wt.Store(self.engine)
            store.set_wasi(wasi)
            store.set_fuel(limits.fuel)
            store.set_limits(memory_size=limits.memory_bytes)
            started = time.perf_counter()
            error: str | None = None
            message = ""
            try:
                instance = self.linker.instantiate(store, self.module)
                start = instance.exports(store)["_start"]
                assert isinstance(start, wt.Func)
                start(store)
            except wt.ExitTrap as e:
                if e.code != 0:
                    error, message = "E_INTERNAL", f"interpreter exited with {e.code}"
            except wt.Trap as e:
                if e.trap_code == wt.TrapCode.OUT_OF_FUEL:
                    error, message = "E_FUEL", f"fuel budget of {limits.fuel} exhausted"
                else:
                    error, message = (
                        "E_MEMORY" if "memory" in str(e) else "E_INTERNAL",
                        str(e).splitlines()[0][:200],
                    )
            except wt.WasmtimeError as e:
                error, message = "E_INTERNAL", str(e).splitlines()[0][:200]
            seconds = time.perf_counter() - started
            fuel_used = limits.fuel - store.get_fuel()
        if error is None and overflow["hit"]:
            error, message = "E_TOO_LARGE", f"output over {limits.output_bytes} bytes"
        if error is not None:
            return SandboxResult(error, message, fuel_used=fuel_used, seconds=seconds)
        try:
            response = json.loads(out)
        except ValueError:
            return SandboxResult("E_INTERNAL", "no response from the guest", [], fuel_used, seconds)
        if "error" in response:
            return SandboxResult(response["error"], response.get("message", ""), [], fuel_used,
                                 seconds)  # fmt: skip
        return SandboxResult(None, "", response["results"], fuel_used, seconds)


def _worker(conn: Connection) -> None:
    interpreter = _Interpreter()
    conn.send("ready")
    while True:
        job = conn.recv()
        if job is None:
            return
        source, ops, limits = job
        try:
            limits["extra_imports"] = tuple(limits["extra_imports"])
            result = interpreter.run(source, ops, Limits(**limits))
        except Exception as e:  # report, never die silently
            result = SandboxResult("E_INTERNAL", f"{type(e).__name__}: {e}"[:200])
        conn.send(asdict(result))


class _Worker:
    def __init__(self, ctx: Any) -> None:
        self.conn, child = ctx.Pipe()
        self.process = ctx.Process(target=_worker, args=(child,), daemon=True)
        self.process.start()
        child.close()
        if not self.conn.poll(60) or self.conn.recv() != "ready":
            self.kill()
            raise RuntimeError("sandbox worker failed to start")

    def kill(self) -> None:
        self.process.kill()
        self.process.join(5)
        self.conn.close()


class SandboxPool:
    """A warm pool of worker processes running sandbox calls one at a time each."""

    def __init__(self, size: int = 2) -> None:
        runtime_path()  # fail fast if the runtime is missing
        self._ctx = mp.get_context("spawn")
        self._size = size
        self._idle: list[_Worker] = []
        self._lock = threading.Lock()
        self._slots = threading.Semaphore(size)
        self.timeouts = 0

    def run(
        self, source: str, ops: list[dict[str, Any]], limits: Limits | None = None
    ) -> SandboxResult:
        limits = limits or Limits()
        with self._slots:
            with self._lock:
                worker = self._idle.pop() if self._idle else None
            worker = worker or _Worker(self._ctx)
            started = time.perf_counter()
            worker.conn.send((source, ops, asdict(limits)))
            if not worker.conn.poll(limits.wall_seconds):
                worker.kill()
                self.timeouts += 1
                return SandboxResult(
                    "E_TIMEOUT",
                    f"wall-clock backstop of {limits.wall_seconds}s fired",
                    seconds=time.perf_counter() - started,
                )
            try:
                result = SandboxResult(**worker.conn.recv())
            except (EOFError, OSError) as e:
                worker.kill()
                return SandboxResult("E_INTERNAL", f"sandbox worker died: {type(e).__name__}")
            with self._lock:
                self._idle.append(worker)
            return result

    def close(self) -> None:
        with self._lock:
            for w in self._idle:
                with contextlib.suppress(OSError):
                    w.conn.send(None)
                w.kill()
            self._idle.clear()


_default: SandboxPool | None = None


def default_pool() -> SandboxPool:
    global _default
    if _default is None:
        _default = SandboxPool(size=int(os.environ.get("ACE_SANDBOX_WORKERS", "2")))
    return _default
