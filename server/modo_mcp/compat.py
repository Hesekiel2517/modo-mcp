"""Pre-flight check for code destined for Modo's Python interpreter.

The target is the version the kit reports in its handshake. Modo 17.1 ships
Python 3.10.10 (verified 2026-10-08); Modo 16 ships 3.9. This module used to
assume 3.9 for everything and so rejected valid code on 17.1 -- match
statements and 'X | Y' unions included. When the kit is too old to report a
version, 3.9 is assumed, the conservative choice.

Worth doing on this side rather than in the kit: it can reject code with a
precise explanation before a round trip, whatever version runs this process.

Two distinct failure modes get conflated easily, so they are separated here:

  * Syntax the 3.9 parser rejects outright (match statements, parenthesised
    context managers). ast.parse(feature_version=(3, 9)) catches these.
  * Code that parses fine in 3.9 but fails at runtime -- above all `X | Y`
    type unions (PEP 604). Annotations are evaluated at definition time in
    3.9, so `def f(x: int | str)` raises TypeError: unsupported operand
    type(s) for |. The parser cannot see it; an AST walk can.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

TARGET = (3, 9)  # assumed when the kit does not report its version


@dataclass
class CompatProblem:
    line: int
    message: str
    suggestion: str

    def __str__(self) -> str:
        return f"line {self.line}: {self.message}\n    -> {self.suggestion}"


def _label(target: tuple[int, int]) -> str:
    return f"{target[0]}.{target[1]}"


def check(code: str, target: tuple[int, int] | None = None) -> list[CompatProblem]:
    """Return everything that would fail on the target Python. Empty: fine."""
    target = tuple(target or TARGET)[:2]
    try:
        tree = ast.parse(code, feature_version=target)
    except SyntaxError as exc:
        return [CompatProblem(
            exc.lineno or 0,
            f"syntax not valid in Python {_label(target)}: {exc.msg}",
            _syntax_suggestion(exc.msg or "", target),
        )]
    if target >= (3, 10):
        # PEP 604 unions evaluate fine from 3.10 on; only the generic checks
        # that hold for every version remain.
        problems = []
        for node in ast.walk(tree):
            problems.extend(_check_typing_generics(node))
        return sorted(problems, key=lambda p: p.line)

    # 'from __future__ import annotations' makes annotations lazy strings, so
    # PEP 604 unions in them are harmless on 3.9. Flagging those would be a
    # false positive -- and would contradict the fix this module recommends.
    lazy_annotations = any(
        isinstance(node, ast.ImportFrom) and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    )

    problems: list[CompatProblem] = []
    for node in ast.walk(tree):
        if not lazy_annotations:
            problems.extend(_check_annotations(node))
        problems.extend(_check_typing_generics(node))
    return sorted(problems, key=lambda p: p.line)


def _syntax_suggestion(message: str, target: tuple[int, int] = TARGET) -> str:
    lowered = message.lower()
    if "pattern matching" in lowered:
        return (f"This Modo runs Python {_label(target)}, which has no match "
                "statement. Use if/elif or a dict dispatch instead.")
    if "parenthesized context managers" in lowered:
        return ("Use nested 'with' statements or a backslash continuation "
                "instead of parenthesised context managers.")
    return f"Rewrite using Python {_label(target)} syntax."


def _annotation_nodes(node: ast.AST):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        args = node.args
        for arg in (list(args.args) + list(args.posonlyargs)
                    + list(args.kwonlyargs)
                    + [args.vararg, args.kwarg]):
            if arg is not None and arg.annotation is not None:
                yield arg.annotation
        if node.returns is not None:
            yield node.returns
    elif isinstance(node, ast.AnnAssign) and node.annotation is not None:
        yield node.annotation


def _check_annotations(node: ast.AST) -> list[CompatProblem]:
    problems = []
    for annotation in _annotation_nodes(node):
        for sub in ast.walk(annotation):
            if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
                problems.append(CompatProblem(
                    getattr(sub, "lineno", 0),
                    "PEP 604 union 'X | Y' in an annotation",
                    "Python 3.9 evaluates annotations at definition time, so "
                    "this raises TypeError at runtime. Use "
                    "typing.Optional[X] / typing.Union[X, Y], or add "
                    "'from __future__ import annotations' at the top.",
                ))
    return problems


_PEP585 = {"list", "dict", "set", "tuple", "frozenset", "type"}


def _check_typing_generics(node: ast.AST) -> list[CompatProblem]:
    """Flag built-in generics only where they are actually evaluated.

    list[str] in an annotation is fine in 3.9 (PEP 585 landed there); as a
    runtime expression such as isinstance checks or variable assignment it is
    not universally safe, so only clearly evaluated positions are reported.
    """
    problems = []
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id == "isinstance":
            for arg in node.args[1:]:
                if (isinstance(arg, ast.Subscript)
                        and isinstance(arg.value, ast.Name)
                        and arg.value.id in _PEP585):
                    problems.append(CompatProblem(
                        getattr(arg, "lineno", 0),
                        f"isinstance() with parameterised generic "
                        f"'{arg.value.id}[...]'",
                        "Not allowed in any version -- use the bare type: "
                        f"isinstance(x, {arg.value.id}).",
                    ))
    return problems


def format_problems(problems: list[CompatProblem],
                    target: tuple[int, int] | None = None) -> str:
    target = tuple(target or TARGET)[:2]
    header = (f"This code will not run in Modo's Python {_label(target)} "
              "interpreter:\n\n")
    body = "\n".join(str(p) for p in problems)
    return header + body
