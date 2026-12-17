"""In-process async interpreter for the attachable console.

Compiles REPL source with top-level ``await`` support and evaluates it in the
engine's own event loop against a curated namespace. Compilation is separated
from evaluation so the server can answer "is this statement complete yet?"
without executing anything.

Design notes / hazards (documented deliberately):

- ``PyCF_ALLOW_TOP_LEVEL_AWAIT`` lets ``await`` appear at module top level. When
  the compiled code object is a coroutine (``CO_COROUTINE`` flag set), evaluating
  it returns a coroutine we ``await`` on the engine loop. This means a
  long-running or blocking statement STALLS the engine until it returns — that is
  inherent to an in-process REPL and is accepted for a debug tool.
- Statements are wrapped so the value of a trailing expression is captured and
  echoed like the standard REPL (``codeop`` / ``code.InteractiveInterpreter``
  only print for pure expressions; we want ``x = await foo()`` to assign and
  ``foo`` to echo its repr).
- All exceptions from evaluated code are caught and formatted into a traceback
  string returned to the client. Nothing raised by user input reaches the engine.
"""

from __future__ import annotations

import ast
import contextlib
import io
import traceback
from typing import Any

# Compile flag enabling ``await`` / ``async for`` / ``async with`` at top level.
# Exposed on the ast module; importing from there avoids a private constant.
_ALLOW_TOP_LEVEL_AWAIT = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT

# CO_COROUTINE flag — set on a code object that must be awaited.
_CO_COROUTINE = 0x0080


class IncompleteInputError(Exception):
    """Raised when the source is a syntactically incomplete (but not invalid) statement."""


def _is_incomplete(source: str) -> bool:
    """Return True if ``source`` looks like an unfinished statement.

    Uses the standard-library ``codeop`` heuristic: it returns ``None`` when the
    input is incomplete and either compiles or raises for complete input. We only
    treat it as incomplete, never as the authoritative compiler (that is
    ``compile_source`` below with top-level-await support).
    """
    import codeop  # noqa: PLC0415

    try:
        result = codeop.compile_command(source, "<shell>", "single")
    except SyntaxError, ValueError, OverflowError:
        return False
    return result is None


def compile_source(source: str) -> tuple[Any, bool]:
    """Compile REPL ``source`` to a code object with top-level await support.

    Wraps the source so a trailing expression statement is captured into a
    well-known variable, letting the caller echo its repr like an interactive
    prompt while still executing assignments and statements.

    Returns:
        ``(code, is_coroutine)`` where ``is_coroutine`` indicates the code must
        be awaited.

    Raises:
        IncompleteInputError: source is an unfinished statement.
        SyntaxError: source is invalid.

    """
    if _is_incomplete(source):
        raise IncompleteInputError

    # Parse to detect a trailing expression we should echo. Parsing in "exec"
    # mode with the await flag mirrors what compile() will accept.
    tree = ast.parse(source, filename="<shell>", mode="exec")

    if tree.body and isinstance(tree.body[-1], ast.Expr):
        # Rewrite the trailing expression `EXPR` into `__shell_result__ = EXPR`
        # so its value survives execution and can be echoed.
        last = tree.body[-1]
        assign = ast.Assign(
            targets=[ast.Name(id="__shell_result__", ctx=ast.Store())],
            value=last.value,
        )
        ast.copy_location(assign, last)
        tree.body[-1] = assign
        ast.fix_missing_locations(tree)

    code = compile(tree, "<shell>", "exec", flags=_ALLOW_TOP_LEVEL_AWAIT)
    is_coroutine = bool(code.co_flags & _CO_COROUTINE)
    return code, is_coroutine


async def evaluate(source: str, namespace: dict[str, Any]) -> str:
    """Compile and evaluate ``source`` against ``namespace`` on the current loop.

    Runs on the engine's event loop (the server schedules it there). stdout
    printed by the statement is captured and included in the returned text, as is
    the repr of a trailing expression. Any exception is formatted as a traceback
    string. Never raises for user-code errors.

    Raises:
        IncompleteInputError: propagated so the server can tag the frame
            ``incomplete`` and the client can request continuation lines.

    """
    code, is_coroutine = compile_source(source)  # may raise IncompleteInputError / SyntaxError

    namespace.pop("__shell_result__", None)
    stdout = io.StringIO()

    try:
        with contextlib.redirect_stdout(stdout):
            result = eval(code, namespace)  # noqa: S307 - a REPL evaluating user input is the whole point
            if is_coroutine:
                await result
    except BaseException:  # REPL surfaces every error as text (even KeyboardInterrupt in code)
        text = stdout.getvalue()
        tb = traceback.format_exc()
        return f"{text}{tb}" if text else tb

    output = stdout.getvalue()
    value = namespace.pop("__shell_result__", None)
    if value is not None:
        rendered = _safe_repr(value)
        output = f"{output}{rendered}\n" if output else f"{rendered}\n"
    return output


def _safe_repr(value: Any) -> str:  # noqa: ANN401 - a REPL renders values of any type
    """repr() that never raises — a broken __repr__ must not break the console."""
    try:
        return repr(value)
    except Exception as exc:
        return f"<unreprable {type(value).__name__}: {exc}>"
