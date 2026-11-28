"""Unit tests for the version-aware pre-flight check.

Default target 3.9 (a kit that does not report its version); Modo 17.1
reports 3.10, where match statements and PEP 604 unions are valid.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

from modo_mcp import compat

CASES = [
    ("match x:\n    case 1:\n        pass", True, "pattern matching"),
    ("def f(x: int | str): pass", True, "PEP 604"),
    ("def f(x: 'int | str'): pass", False, ""),
    ("from __future__ import annotations\ndef f(x: int | str): pass", False, ""),
    ("def f(x: list[str]) -> dict[str, int]: pass", False, ""),
    ("a = 1 | 2", False, ""),
    ("x: int | None = None", True, "PEP 604"),
    ("isinstance(x, list[str])", True, "isinstance"),
    ("import lx\nlx.eval('item.create mesh')", False, ""),
    ("for i in range(3):\n    lx.eval('poly.bevel inset:0.01')", False, ""),
]

failed = 0
for code, should_flag, needle in CASES:
    problems = compat.check(code)
    flagged = bool(problems)
    label = code.replace("\n", " | ")[:52]
    ok = flagged == should_flag
    if ok and needle and problems:
        ok = any(needle.lower() in str(p).lower() for p in problems)
    print(("  PASS  " if ok else "  FAIL  ") + label)
    if not ok:
        failed += 1
        print("        got:", [str(p) for p in problems])

CASES_310 = [
    ("match x:\n    case 1:\n        pass", False, ""),
    ("def f(x: int | str): pass", False, ""),
    ("x: int | None = None", False, ""),
    ("isinstance(x, list[str])", True, "isinstance"),
    ("with (open('a') as a, open('b') as b):\n    pass", False, ""),
]
for code, should_flag, needle in CASES_310:
    problems = compat.check(code, (3, 10))
    ok = bool(problems) == should_flag
    if ok and needle and problems:
        ok = any(needle.lower() in str(p).lower() for p in problems)
    print(("  PASS  " if ok else "  FAIL  ") + "3.10: " + code.replace("\n", " | ")[:46])
    if not ok:
        failed += 1
        print("        got:", [str(p) for p in problems])

text = compat.format_problems(compat.check("match x:\n    case 1:\n        pass"), (3, 9))
ok = "3.9" in text
print(("  PASS  " if ok else "  FAIL  ") + "message names the target version")
failed += 0 if ok else 1

total = len(CASES) + len(CASES_310) + 1
print(f"\n{total - failed} passed, {failed} failed")
sys.exit(1 if failed else 0)
