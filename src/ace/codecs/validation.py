"""Static validation of agent-written codec source, before it may run anywhere.

This is a fast first gate, not the security boundary (the WASI sandbox is). Source
that fails it never reaches the sandbox: the candidate is quarantined with the
reasons. The checks follow docs/protocol-abi.md.
"""

import ast
from dataclasses import dataclass

from ace.sandbox import ALLOWED_IMPORTS, FORBIDDEN_BUILTINS

MAX_SOURCE_BYTES = 64 << 10


@dataclass(frozen=True)
class Problem:
    code: str
    message: str
    line: int | None = None


def validate_source(source: str) -> list[Problem]:
    """Every problem found; an empty list means the source may go to the sandbox."""
    size = len(source.encode("utf-8"))
    if size > MAX_SOURCE_BYTES:
        return [Problem("too_large", f"source is {size} bytes, over {MAX_SOURCE_BYTES}")]
    try:
        tree = ast.parse(source, "codec.py")
    except SyntaxError as e:
        return [Problem("syntax", str(e.msg), e.lineno)]
    problems: list[Problem] = []
    top = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    assigned = {
        t.id: n.value
        for n in tree.body
        if isinstance(n, ast.Assign)
        for t in n.targets
        if isinstance(t, ast.Name)
    }
    abi = assigned.get("ABI_VERSION")
    if not (isinstance(abi, ast.Constant) and abi.value == 1):
        problems.append(Problem("abi", "ABI_VERSION = 1 must be set at top level"))
    stateful = assigned.get("STATEFUL")
    is_stateful = isinstance(stateful, ast.Constant) and stateful.value is True
    required = ("encode", "decode", "initial_state") if is_stateful else ("encode", "decode")
    for name in required:
        if name not in top:
            problems.append(Problem("abi", f"a top-level function {name} is required"))
    for node in ast.walk(tree):
        line = getattr(node, "lineno", None)
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] not in ALLOWED_IMPORTS:
                    problems.append(Problem("import", f"import of {alias.name!r}", line))
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if node.level != 0 or root not in ALLOWED_IMPORTS:
                problems.append(Problem("import", f"import from {node.module!r}", line))
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_BUILTINS:
            problems.append(Problem("forbidden", f"use of {node.id!r}", line))
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            problems.append(Problem("forbidden", f"dunder attribute {node.attr!r}", line))
        elif isinstance(node, ast.Name) and node.id.startswith("__") and node.id != "__name__":
            problems.append(Problem("forbidden", f"dunder name {node.id!r}", line))
    return problems


def is_stateful(source: str) -> bool:
    """True when the source declares ``STATEFUL = True`` at top level."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    return any(
        isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "STATEFUL" for t in n.targets)
        and isinstance(n.value, ast.Constant)
        and n.value.value is True
        for n in tree.body
    )
