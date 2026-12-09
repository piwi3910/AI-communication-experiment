"""The guest program: host-owned code that runs inside the WASI interpreter.

It reads one request from stdin (the codec source and a list of operations), loads
the codec with a guarded import and without file, eval or exec builtins, runs each
operation, checks every result's type and size, and writes one JSON response to
stdout. The agent's code never sees the request framing or anything of the host.
This module only holds the program text; it is never imported inside the guest.
"""

GUEST = r"""
import sys, json, base64, builtins, io

_stdout = sys.stdout
sys.stdout = io.StringIO()  # whatever the codec prints is discarded

LIMITS = json.loads(sys.argv[1])
raw = sys.stdin.read(LIMITS["max_request"] + 1)
if len(raw) > LIMITS["max_request"]:
    _stdout.write(json.dumps({"error": "E_REQUEST", "message": "request too large"}))
    raise SystemExit(0)
request = json.loads(raw)
ALLOWED = frozenset(LIMITS["allowed_imports"])
FORBIDDEN = frozenset(LIMITS["forbidden_builtins"])
_real_import = builtins.__import__


def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level != 0 or name.split(".")[0] not in ALLOWED:
        raise ImportError(f"import of {name!r} is not allowed")
    return _real_import(name, globals, locals, fromlist, level)


safe = {k: getattr(builtins, k) for k in dir(builtins) if k not in FORBIDDEN}
safe["__import__"] = _guarded_import
codec = {"__builtins__": safe, "__name__": "codec"}


def fail(code, message):
    _stdout.write(json.dumps({"error": code, "message": str(message)[:300]}))
    raise SystemExit(0)


try:
    exec(compile(request["source"], "codec.py", "exec"), codec)
except MemoryError:
    fail("E_MEMORY", "out of memory while loading the codec")
except BaseException as e:
    fail("E_LOAD", f"{type(e).__name__}: {e}")

if codec.get("ABI_VERSION") != 1:
    fail("E_ABI", "ABI_VERSION must be 1")
if not callable(codec.get("encode")) or not callable(codec.get("decode")):
    fail("E_ABI", "a codec defines encode and decode")
stateful = codec.get("STATEFUL", False) is True
if stateful and not callable(codec.get("initial_state")):
    fail("E_ABI", "a stateful codec defines initial_state")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode()


def checked_state(state):
    size = len(canonical(state))
    if size > LIMITS["max_state"]:
        raise ValueError(f"E_TOO_LARGE:state is {size} bytes, over {LIMITS['max_state']}")
    return state


results = []
for op in request["ops"]:
    kind = op.get("op")
    try:
        if kind == "encode":
            out = codec["encode"](op["payload"], op.get("state")) if stateful \
                else codec["encode"](op["payload"])
            data, state = out if stateful else (out, None)
            if not isinstance(data, (bytes, bytearray)):
                raise TypeError(f"E_TYPE:encode returned {type(data).__name__}, not bytes")
            if len(data) > LIMITS["max_message"]:
                raise ValueError(f"E_TOO_LARGE:message is {len(data)} bytes, "
                                 f"over {LIMITS['max_message']}")
            r = {"ok": True, "data": base64.b64encode(bytes(data)).decode()}
            if stateful:
                r["state"] = checked_state(state)
        elif kind == "decode":
            data = base64.b64decode(op["data"])
            out = codec["decode"](data, op.get("state")) if stateful else codec["decode"](data)
            payload, state = out if stateful else (out, None)
            if not isinstance(payload, dict):
                raise TypeError(f"E_TYPE:decode returned {type(payload).__name__}, not dict")
            size = len(canonical(payload))
            if size > LIMITS["max_payload"]:
                raise ValueError(f"E_TOO_LARGE:payload is {size} bytes, "
                                 f"over {LIMITS['max_payload']}")
            r = {"ok": True, "payload": payload}
            if stateful:
                r["state"] = checked_state(state)
        elif kind == "initial_state" and stateful:
            r = {"ok": True, "state": checked_state(codec["initial_state"]())}
        else:
            r = {"ok": False, "error": "E_OP", "message": f"unknown operation {kind!r}"}
    except MemoryError:
        r = {"ok": False, "error": "E_MEMORY", "message": "out of memory"}
    except RecursionError:
        r = {"ok": False, "error": "E_CODEC", "message": "maximum recursion depth exceeded"}
    except BaseException as e:
        text = str(e)
        code, _, message = text.partition(":")
        if code in ("E_TYPE", "E_TOO_LARGE"):
            r = {"ok": False, "error": code, "message": message[:300]}
        else:
            err = "E_ENCODE" if kind == "encode" else "E_DECODE"
            r = {"ok": False, "error": err, "message": f"{type(e).__name__}: {text}"[:300]}
    results.append(r)
_stdout.write(json.dumps({"results": results}, separators=(",", ":")))
"""
