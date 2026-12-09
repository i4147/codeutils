"""codeutils -- a single-file helper module for working with Python code and files.

Every source-to-source transformation in this module is built on top of
`LibCST <https://libcst.readthedocs.io>`_, Facebook's lossless Concrete Syntax
Tree parser.  Because LibCST preserves all formatting (whitespace, comments,
blank lines) round-trip, every helper here only touches exactly the nodes it
is asked to touch and leaves the rest of the file byte-identical.

Classes
-------
``LibCstStripper``
    Strip comments / docstrings from code or files with fine-grained
    preservation rules (shebangs, ``# type:`` / ``# fmt`` / ``# noqa`` style
    language directives, the module docstring, commented-out code).
``ImportHelper``
    Lazy-import rewriting (``lazify`` / ``unlazify``), import sorting,
    joining + deduplication, and removal of unused imports.  Usage analysis
    is powered by LibCST's scope metadata, so it is name-resolution aware,
    not just textual.
``CodeFormatter``
    ``custom_formatter`` collapses multi-line dict / list / set / tuple /
    call literals onto a single line and rewrites short function bodies as
    one-liners (``def f(): return 1``).  ``code_sorter`` reorders a module
    into imports -> constants -> classes -> functions -> the rest.
``Annotator``
    Heuristic multi-pass type annotator for variables, function returns and
    call-site-inferred parameters, plus ``unnotate`` to strip all type
    annotations again.
``ArgHelper``
    CLI-source surgery: add short flags to argparse / click / typer option
    definitions, ANSI-colorise unified diffs, and inject cache / undo /
    backup support into a module via decorators.
``RunParallel``
    Run a callable over many inputs (typically files) through one of many
    parallelisation backends: ``multiprocessing.Pool`` methods
    (``apply_async`` / ``map`` / ``starmap`` / ``imap`` / ``imap_unordered``
    / ``map_async`` / ``starmap_async``) or ``concurrent.futures``
    executors (process / thread / interpreter pools).

Conventions used by every transforming method
---------------------------------------------
*   The first argument is ``code_or_file``: either a string containing
    Python source, a filesystem path (``str`` / ``pathlib.Path`` /
    ``os.PathLike``), or a file object with a ``read()`` method.  A string
    is treated as a *path* when it is a single line that *looks* like one
    (ends in ``.py``, starts with ``/`` ``./`` ``../`` ``~`` or contains a
    path separator) -- and a clear error is raised when such a file does
    not exist; everything else is treated as source code.
*   ``inplace=True`` rewrites the file when the input was a file (it is
    silently ignored for plain code strings).  ``codeutils`` never writes
    anywhere unless ``inplace=True`` was passed.
*   Transforming methods return the new source as a string; exceptions are
    raised as :class:`CodeUtilsError` subclasses on parse failures or
    invalid arguments.

Requirements: Python 3.12+, ``libcst >= 1.0``.  No other third-party
dependencies (``RunParallel`` intentionally ships *without* joblib).
"""

from __future__ import annotations

import dataclasses
import difflib
import glob as _glob
import os
import pathlib
import re
import sys
from concurrent.futures import Executor, ProcessPoolExecutor, ThreadPoolExecutor
from multiprocessing import Pool
from typing import Any, Callable, Iterable, Iterator, Sequence

import libcst as cst
import libcst.metadata as cst_metadata
from libcst import RemovalSentinel  # re-exported for typing of visitor returns

__version__ = "1.0.0"

__all__ = [
    "CodeUtilsError",
    "ParseError",
    "LibCstStripper",
    "ImportHelper",
    "CodeFormatter",
    "Annotator",
    "ArgHelper",
    "RunParallel",
    "RemovalSentinel",
]


# ---------------------------------------------------------------------------
# Errors and low-level source I/O
# ---------------------------------------------------------------------------


class CodeUtilsError(Exception):
    """Base class for every error raised by :mod:`codeutils`."""


class ParseError(CodeUtilsError):
    """The given source could not be parsed by LibCST."""


def _read_file(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _looks_like_path(text: str) -> bool:
    """Heuristic: does this single-line string look like a filesystem path?"""
    if "\n" in text or "\r" in text:
        return False
    if text.endswith((".py", ".pyw", ".pyi")):
        return True
    if text.startswith(("/", "./", "../", "~", "\\\\", "C:")):
        return True
    return os.sep in text or (os.altsep or "") in text and os.altsep is not None and os.altsep in text


def _resolve_source(code_or_file: str | os.PathLike | Any) -> tuple[str, str | None]:
    """Normalise the ``code_or_file`` argument of every public method.

    Returns ``(source_text, path_or_None)``.  ``path`` is non-``None`` only
    when the input referred to a real file.
    """
    if isinstance(code_or_file, (os.PathLike, pathlib.Path)):
        path = os.fspath(code_or_file)
        if not os.path.isfile(path):
            raise CodeUtilsError(f"file not found: {path!r}")
        return _read_file(path), path
    if isinstance(code_or_file, str):
        if os.path.isfile(code_or_file):
            return _read_file(code_or_file), code_or_file
        if _looks_like_path(code_or_file):
            raise CodeUtilsError(
                f"input {code_or_file!r} looks like a file path but no such file exists; "
                "pass the source text itself, or create the file first"
            )
        return code_or_file, None
    if hasattr(code_or_file, "read"):
        data = code_or_file.read()
        if isinstance(data, bytes):
            data = data.decode("utf-8", errors="replace")
        return data, None
    raise TypeError(
        "code_or_file must be source code (str), a path (str / pathlib.Path / os.PathLike) "
        f"or a file-like object, got {type(code_or_file).__name__}"
    )


def _parse(source: str) -> cst.Module:
    try:
        return cst.parse_module(source)
    except cst.ParserSyntaxError as exc:
        raise ParseError(f"could not parse source: {exc}") from exc


def _render(module: cst.Module, original: str) -> str:
    """Serialise a transformed module, keeping the original's final-newline
    behaviour (LibCST can drop the trailing newline when the last statement
    was rebuilt by us)."""
    code = module.code
    if original.endswith("\n") and code and not code.endswith("\n"):
        code += "\n"
    if code.endswith("\n") and not original.endswith("\n"):
        code = code[:-1]
    return code


def _write_file(path: str, code: str) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(code)


def _apply(
    code_or_file: str | os.PathLike | Any,
    make_visitor: Callable[[], cst.CSTTransformer],
    *,
    inplace: bool = False,
) -> tuple[str, str | None, bool]:
    """Shared pipeline: resolve input -> parse -> visit -> render -> (maybe) write.

    Returns ``(new_source, path, changed)``.
    """
    source, path = _resolve_source(code_or_file)
    tree = _parse(source)
    new_tree = tree.visit(make_visitor())
    code = _render(new_tree, source)
    changed = code != source
    if path is not None and inplace and changed:
        _write_file(path, code)
    return code, path, changed


# ---------------------------------------------------------------------------
# Comment / docstring classification helpers
# ---------------------------------------------------------------------------

# Language/linter directives that must survive comment stripping when
# ``preserve_lang_directives`` is on:  "# type: int", "# type: ignore",
# "# fmt: off/on", "# noqa", "# noqa: E501", "# pylint: disable=W",
# "# pragma: no cover", "# isort: skip", "# mypy: ...", "# ruff: ...",
# "# pyright: ...", "# pyre: ...", "# coverage: ...", "# bandit: ...".
_DIRECTIVE_RE = re.compile(
    r"""^!?\s*(?:
          type\s*:                                    # mypy / legacy type comments
        | type-ignore | type:ignore                   # spelling variants
        | noqa(\s*[:,]\s*[A-Z0-9,]+)?                 # flake8 / ruff suppression
        | fmt\s*:\s*(?:off|on|skip|pass)?             # black / formatters
        | (?:pylint|flake8|mypy|isort|ruff|pyright|pyre
           |coverage|pragma|cython|bandit|vulture|xdist|typeguard)\s*:
    )""",
    re.VERBOSE | re.IGNORECASE,
)


def _comment_body(comment_value: str) -> str:
    """Text of a ``# ...`` comment without the leading ``#`` (and one space)."""
    body = comment_value.lstrip("#").strip()
    return body


def _is_shebang(comment_value: str) -> bool:
    return comment_value.startswith("#!")


def _is_directive(comment_value: str) -> bool:
    return bool(_DIRECTIVE_RE.match(_comment_body(comment_value)))


def _statements_from_text(text: str) -> list[cst.BaseStatement] | None:
    """Parse ``text``; return its statements, or ``None`` on syntax error."""
    try:
        module = cst.parse_module(text)
    except Exception:
        return None
    return list(module.body)


def _is_bare_noise(stmt: cst.BaseStatement) -> bool:
    """True for statements that are *not* convincing commented-out code:
    bare names (``noqa``), bare string literals and attribute chains."""
    if not isinstance(stmt, cst.SimpleStatementLine) or len(stmt.body) != 1:
        return False
    expr = stmt.body[0]
    if not isinstance(expr, cst.Expr):
        return False
    # bare Name / string literal / dotted attribute chain -> noise
    if isinstance(expr.value, (cst.Name, cst.Attribute)):
        return True
    if isinstance(expr.value, cst.SimpleString):
        return True
    return False


def _comment_group_is_code(comment_values: Sequence[str]) -> bool:
    """Do consecutive comment lines, taken together, look like commented-out
    Python code?  Used by ``preserve_commented_out_code``."""
    if not comment_values:
        return False
    bodies = [_comment_body(v) for v in comment_values]
    if any(not b for b in bodies):
        return False
    if any(_is_shebang(v) or _is_directive(v) for v in comment_values):
        return False
    text = "\n".join(bodies)
    stmts = _statements_from_text(text)
    if not stmts:
        return False
    return any(not _is_bare_noise(s) for s in stmts)


# ---------------------------------------------------------------------------
# LibCstStripper
# ---------------------------------------------------------------------------


class _CommentStripper(cst.CSTTransformer):
    """Removes comments according to the flags of :class:`LibCstStripper`.

    Comments live in exactly five places in a LibCST tree:

    1. ``Module.header`` / ``Module.footer`` -- comments before the first /
       after the last statement;
    2. ``<statement>.leading_lines`` -- standalone comments above a
       statement (simple and compound statements alike);
    3. ``IndentedBlock.header`` -- comments at the top of an indented body;
    4. ``TrailingWhitespace.comment`` -- inline comments at the end of a
       line;
    5. ``ParenthesizedWhitespace`` inside brackets -- same as (4) but for
       comments inside multi-line dict/list/call literals.
    """

    def __init__(
        self,
        strip_comments: bool,
        strip_inline: bool,
        preserve_shebangs: bool,
        preserve_directives: bool,
        preserve_commented_code: bool,
    ) -> None:
        self._strip_comments = strip_comments
        self._strip_inline = strip_inline
        self._preserve_shebangs = preserve_shebangs
        self._preserve_directives = preserve_directives
        self._preserve_commented_code = preserve_commented_code

    # -- classification ---------------------------------------------------

    def _keep_comment(self, comment: cst.Comment) -> bool:
        value = comment.value
        if self._preserve_shebangs and _is_shebang(value):
            return True
        if self._preserve_directives and _is_directive(value):
            return True
        if self._preserve_commented_code and _comment_group_is_code([value]):
            return True
        return False

    def _filter_lines(self, lines: Sequence[cst.EmptyLine]) -> tuple[cst.EmptyLine, ...]:
        """Filter standalone comment lines (``EmptyLine`` with a comment).

        Consecutive comment lines are handled as a group so that
        ``preserve_commented_out_code`` can keep multi-line commented-out
        blocks; within such a run, individually protected lines (shebangs,
        directives) always survive.
        """
        if not self._strip_comments:
            return tuple(lines)
        out: list[cst.EmptyLine] = []
        i, n = 0, len(lines)
        while i < n:
            line = lines[i]
            if line.comment is None:
                out.append(line)  # blank line: keep, and it breaks a comment run
                i += 1
                continue
            # gather the maximal run of consecutive comment lines
            j = i
            run: list[cst.EmptyLine] = []
            while j < n and lines[j].comment is not None:
                run.append(lines[j])
                j += 1
            if any(self._keep_comment(e.comment) for e in run):  # type: ignore[arg-type]
                for e in run:
                    if self._keep_comment(e.comment):  # type: ignore[arg-type]
                        out.append(e)
            elif self._preserve_commented_code and _comment_group_is_code(
                [e.comment.value for e in run]  # type: ignore[union-attr]
            ):
                out.extend(run)
            # otherwise the whole run is dropped
            i = j
        return tuple(out)

    # -- statement / block plumbing ---------------------------------------

    def _strip_trailing(self, tw: cst.TrailingWhitespace) -> cst.TrailingWhitespace:
        if self._strip_inline and tw.comment is not None and not self._keep_comment(tw.comment):
            # also drop the spaces that preceded the comment, so removing an
            # inline comment does not leave trailing whitespace behind
            return tw.with_changes(comment=None, whitespace=cst.SimpleWhitespace(""))
        return tw

    def _fix_simple_line(self, node: cst.SimpleStatementLine) -> cst.SimpleStatementLine:
        node = node.with_changes(
            leading_lines=self._filter_lines(node.leading_lines),
            trailing_whitespace=self._strip_trailing(node.trailing_whitespace),
        )
        return node

    def leave_SimpleStatementLine(
        self, original_node: cst.SimpleStatementLine, updated_node: cst.SimpleStatementLine
    ) -> cst.SimpleStatementLine:
        return self._fix_simple_line(updated_node)

    def leave_SimpleStatementSuite(
        self, original_node: cst.SimpleStatementSuite, updated_node: cst.SimpleStatementSuite
    ) -> cst.SimpleStatementSuite:
        return updated_node.with_changes(trailing_whitespace=self._strip_trailing(updated_node.trailing_whitespace))

    def _fix_compound(self, node: Any) -> Any:
        if getattr(node, "leading_lines", None):
            node = node.with_changes(leading_lines=self._filter_lines(node.leading_lines))
        return node

    def leave_FunctionDef(self, original_node: cst.FunctionDef, updated_node: cst.FunctionDef) -> cst.FunctionDef:
        return self._fix_compound(updated_node)

    def leave_ClassDef(self, original_node: cst.ClassDef, updated_node: cst.ClassDef) -> cst.ClassDef:
        return self._fix_compound(updated_node)

    def leave_If(self, original_node: cst.If, updated_node: cst.If) -> cst.If:
        return self._fix_compound(updated_node)

    def leave_While(self, original_node: cst.While, updated_node: cst.While) -> cst.While:
        return self._fix_compound(updated_node)

    def leave_For(self, original_node: cst.For, updated_node: cst.For) -> cst.For:
        return self._fix_compound(updated_node)

    def leave_With(self, original_node: cst.With, updated_node: cst.With) -> cst.With:
        return self._fix_compound(updated_node)

    def leave_Try(self, original_node: cst.Try, updated_node: cst.Try) -> cst.Try:
        return self._fix_compound(updated_node)

    def leave_TryStar(self, original_node: cst.TryStar, updated_node: cst.TryStar) -> cst.TryStar:
        return self._fix_compound(updated_node)

    def leave_Match(self, original_node: cst.Match, updated_node: cst.Match) -> cst.Match:
        return self._fix_compound(updated_node)

    def leave_IndentedBlock(
        self, original_node: cst.IndentedBlock, updated_node: cst.IndentedBlock
    ) -> cst.IndentedBlock:
        # ``IndentedBlock.header`` is a single TrailingWhitespace (whitespace,
        # an optional inline comment and the newline after the ``:``).
        return updated_node.with_changes(header=self._strip_trailing(updated_node.header))

    def leave_Module(self, original_node: cst.Module, updated_node: cst.Module) -> cst.Module:
        header = updated_node.header
        footer = updated_node.footer
        if header:
            header = self._filter_lines(header)
        if footer:
            footer = self._filter_lines(footer)
        return updated_node.with_changes(header=header, footer=footer)


class _DocstringStripper(cst.CSTTransformer):
    """Removes docstrings from a module, functions, classes and methods.

    A *docstring* is the first statement of a body whose expression is a
    plain string literal (a :class:`libcst.SimpleString` or a concatenation
    of them).  f-strings do not count.  When a body consists only of its
    docstring, a ``pass`` statement is substituted so the code stays valid.
    """

    def __init__(self, *, preserve_module_docstring: bool) -> None:
        self._preserve_module_docstring = preserve_module_docstring

    @staticmethod
    def _is_docstring(stmt: cst.BaseStatement) -> bool:
        if not isinstance(stmt, cst.SimpleStatementLine) or len(stmt.body) != 1:
            return False
        expr = stmt.body[0]
        if not isinstance(expr, cst.Expr):
            return False
        value = expr.value
        if isinstance(value, cst.SimpleString):
            return True
        if isinstance(value, cst.ConcatenatedString):
            return all(isinstance(p, cst.SimpleString) for p in value.parts)
        return False

    def _strip_body(self, body: cst.BaseSuite) -> cst.BaseSuite:
        stmts = body.body if hasattr(body, "body") else ()
        if stmts and self._is_docstring(stmts[0]):
            new_stmts = tuple(stmts[1:])
            if not new_stmts:
                new_stmts = (cst.SimpleStatementLine(body=[cst.Pass()]),)
            return body.with_changes(body=new_stmts)
        return body

    def leave_Module(self, original_node: cst.Module, updated_node: cst.Module) -> cst.Module:
        stmts = updated_node.body
        if stmts and self._is_docstring(stmts[0]) and not self._preserve_module_docstring:
            # a module body can become empty without a ``pass``
            return updated_node.with_changes(body=tuple(stmts[1:]))
        return updated_node

    def leave_IndentedBlock(
        self, original_node: cst.IndentedBlock, updated_node: cst.IndentedBlock
    ) -> cst.IndentedBlock:
        return self._strip_body(updated_node)


class LibCstStripper:
    """Strip comments and/or docstrings from Python code or files.

    All heavy lifting happens on the LibCST tree, so the output stays
    syntactically valid and everything you did not ask to strip (blank
    lines, string literals, formatting) is preserved exactly.

    Parameters
    ----------
    strip_inline_comments:
        Remove comments that share a line with code (``x = 1  # noqa``).
    strip_comments:
        Remove standalone comment lines (leading comments, block headers,
        module header/footer comments).  Implies nothing about inline
        comments -- the two flags are independent.
    strip_docstrings:
        Remove module, class, function and method docstrings.
    preserve_shebangs:
        Keep ``#!`` lines (always in the module header).
    preserve_lang_directives:
        Keep *language/linter directives*: ``# type: ...``, ``# noqa``,
        ``# fmt: off/on``, ``# pylint: ...``, ``# mypy: ...``,
        ``# pragma: ...``, ``# isort/ruff/pyright/pyre/coverage: ...``.
        This protects both standalone and inline occurrences.
    preserve_module_docstring:
        Keep the module-level docstring even when ``strip_docstrings``.
    preserve_commented_out_code:
        Keep comment *groups* that parse as Python code (e.g. a commented
        ``# import os`` line or a commented-out function) instead of
        deleting them with the rest of the comments.

    Examples
    --------
    >>> stripper = LibCstStripper(strip_docstrings=True)
    >>> stripped = stripper.strip("sample.py", inplace=True)  # rewrites the file
    >>> code = LibCstStripper().strip_code(source)  # string in, string out

    ``strip`` returns ``True`` when the source actually changed.
    """

    def __init__(
        self,
        *,
        strip_inline_comments: bool = True,
        strip_comments: bool = True,
        strip_docstrings: bool = True,
        preserve_shebangs: bool = True,
        preserve_lang_directives: bool = True,
        preserve_module_docstring: bool = False,
        preserve_commented_out_code: bool = False,
    ) -> None:
        self.strip_inline_comments = strip_inline_comments
        self.strip_comments = strip_comments
        self.strip_docstrings = strip_docstrings
        self.preserve_shebangs = preserve_shebangs
        self.preserve_lang_directives = preserve_lang_directives
        self.preserve_module_docstring = preserve_module_docstring
        self.preserve_commented_out_code = preserve_commented_out_code

    # -- public API ---------------------------------------------------------

    def strip(self, code_or_file: str | os.PathLike | Any, *, inplace: bool = True) -> bool:
        """Strip comments/docstrings; return ``True`` if anything changed.

        When the input is a file and ``inplace`` is true (the default), the
        file is rewritten with the stripped source.  With ``inplace=False``
        the file is only read.
        """
        code, _path, changed = self._run(code_or_file, inplace=inplace)
        return changed

    def strip_code(self, code: str) -> str:
        """Convenience wrapper: source in, stripped source out."""
        code, _path, _changed = self._run(code, inplace=False)
        return code

    def strip_file(self, path: str | os.PathLike, *, inplace: bool = True) -> bool:
        """Convenience wrapper for file inputs."""
        return self.strip(path, inplace=inplace)

    # -- internals ----------------------------------------------------------

    def _run(self, code_or_file: str | os.PathLike | Any, *, inplace: bool) -> tuple[str, str | None, bool]:
        source, path = _resolve_source(code_or_file)
        tree = _parse(source)
        if self.strip_comments or self.strip_inline_comments:
            tree = tree.visit(
                _CommentStripper(
                    strip_comments=self.strip_comments,
                    strip_inline=self.strip_inline_comments,
                    preserve_shebangs=self.preserve_shebangs,
                    preserve_directives=self.preserve_lang_directives,
                    preserve_commented_code=self.preserve_commented_out_code,
                )
            )
        if self.strip_docstrings:
            tree = tree.visit(_DocstringStripper(preserve_module_docstring=self.preserve_module_docstring))
        code = _render(tree, source)
        changed = code != source
        if path is not None and inplace and changed:
            _write_file(path, code)
        return code, path, changed


# ---------------------------------------------------------------------------
# Shared import machinery
# ---------------------------------------------------------------------------


def _dotted(node: cst.BaseExpression) -> str:
    """Render a ``Name`` / ``Attribute`` chain like ``os.path`` as a string."""
    if isinstance(node, cst.Name):
        return node.value
    if isinstance(node, cst.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr.value}" if base else node.attr.value
    return ""


def _scope_chain(scope: Any) -> list[Any]:
    """Scope chain from ``scope`` up to (excluding) the global scope.

    The walk is guarded: ``BuiltinScope.parent`` points back to the
    ``GlobalScope``-adjacent builtin scope, and a naive ``while`` loop can
    spin forever on it.
    """
    chain: list[Any] = []
    seen: set[int] = set()
    cur = scope
    while cur is not None and id(cur) not in seen and not isinstance(cur, cst_metadata.scope_provider.GlobalScope):
        seen.add(id(cur))
        chain.append(cur)
        cur = cur.parent
    return chain


def _binding_for_alias(kind: str, alias_str: str, asname_str: str | None) -> str:
    """Name the alias binds in its scope: the asname, else the first dotted
    segment (``import os.path`` binds ``os``; ``from m import n`` binds ``n``)."""
    if asname_str:
        return asname_str
    if kind == "import":
        return alias_str.split(".")[0]
    return alias_str.split(".")[0]


@dataclasses.dataclass
class _AliasEntry:
    """One ``ImportAlias`` together with the statement it lives in."""

    stmt: cst.SimpleStatementLine
    imp: cst.Union[cst.Import, cst.ImportFrom]
    alias: cst.ImportAlias
    kind: str  # "import" | "from"
    module_str: str  # dotted module for from-imports, "" for plain imports
    relative: int  # number of leading dots (from-imports)
    alias_str: str  # dotted name of alias.name
    asname_str: str | None
    binding: str
    keys: tuple[str, ...]  # scope-assignment names that represent uses of this alias

    @property
    def key(self) -> tuple[str, int, str, str, str | None]:
        """Identity of this alias for dedup purposes."""
        return (self.kind, self.relative, self.module_str, self.alias_str, self.asname_str)


def _alias_asname_str(alias: cst.ImportAlias) -> str | None:
    if alias.asname is not None:
        return alias.asname.name.value
    return None


def _entries_of_statement(stmt: cst.SimpleStatementLine, scope: Any) -> list[_AliasEntry] | None:
    """Parse one import statement into alias entries; ``None`` if it is not
    a plain import statement (e.g. it contains ``import *``)."""
    if len(stmt.body) != 1:
        return None
    small = stmt.body[0]
    entries: list[_AliasEntry] = []
    if isinstance(small, cst.Import):
        for alias in small.names:
            if not isinstance(alias, cst.ImportAlias):
                return None
            alias_str = _dotted(alias.name)
            asname_str = _alias_asname_str(alias)
            binding = _binding_for_alias("import", alias_str, asname_str)
            keys = (alias_str, binding) if alias_str != binding else (binding,)
            entries.append(_AliasEntry(stmt, small, alias, "import", "", 0, alias_str, asname_str, binding, keys))
    elif isinstance(small, cst.ImportFrom):
        module_str = _dotted(small.module) if small.module is not None else ""
        relative = len(small.relative or ())
        for alias in small.names:
            if not isinstance(alias, cst.ImportAlias):
                return None  # ``from x import *`` -- cannot track
            alias_str = _dotted(alias.name)
            asname_str = _alias_asname_str(alias)
            binding = _binding_for_alias("from", alias_str, asname_str)
            entries.append(
                _AliasEntry(
                    stmt, small, alias, "from", module_str, relative, alias_str, asname_str, binding, (binding,)
                )
            )
    else:
        return None
    return entries


class _ImportRegistry:
    """Every import alias in a module, grouped by the scope it lives in.

    ``direct_stmt_ids`` records the import statements that sit *directly*
    in a function/class body (not nested inside ``if`` / ``try`` / loops),
    which is what :meth:`ImportHelper.unlazify` is allowed to hoist.
    """

    def __init__(self, tree: cst.Module, scopes: dict) -> None:
        self.scopes = scopes
        self.module_entries: list[_AliasEntry] = []
        self.function_entries: dict[int, list[_AliasEntry]] = {}  # id(stmt) -> entries
        self.direct_stmt_ids: set[int] = set()
        self._scope_of_stmt: dict[int, Any] = {}
        self._collect(tree)

    def _collect(self, tree: cst.Module) -> None:
        def walk(node: cst.CSTNode, in_def_body: bool) -> None:
            if isinstance(node, cst.SimpleStatementLine):
                entries = _entries_of_statement(node, None)
                if entries:
                    scope = self.scopes.get(node)
                    if isinstance(scope, cst_metadata.scope_provider.GlobalScope):
                        self.module_entries.extend(entries)
                    else:
                        self.function_entries[id(node)] = entries
                        if in_def_body:
                            self.direct_stmt_ids.add(id(node))
                    self._scope_of_stmt[id(node)] = scope
                return
            if isinstance(node, (cst.FunctionDef, cst.ClassDef)) and isinstance(node.body, cst.IndentedBlock):
                for child in node.body.body:
                    walk(child, in_def_body=True)
                return
            if isinstance(node, (cst.If, cst.While, cst.For, cst.With, cst.Try, cst.TryStar, cst.Match)):
                for field in ("body", "orelse", "finalbody", "handlers", "cases", "items"):
                    val = getattr(node, field, None)
                    if val is None:
                        continue
                    children = val if isinstance(val, (list, tuple)) else [val]
                    for child in children:
                        if isinstance(child, cst.CSTNode):
                            walk(child, in_def_body=False)
                return
            # fallback: iterate any ``body`` sequence (match cases etc.)
            val = getattr(node, "body", None)
            if isinstance(val, (list, tuple)):
                for child in val:
                    if isinstance(child, cst.CSTNode):
                        walk(child, in_def_body=False)

        walk(tree, in_def_body=False)

    def scope_of(self, stmt: cst.SimpleStatementLine) -> Any:
        return self._scope_of_stmt.get(id(stmt))


def _def_scope_maps(scopes: dict) -> tuple[dict[int, cst.FunctionDef], dict[int, cst.ClassDef]]:
    """Map ``id(scope)`` -> the def node that defines it, for every function
    and class in the tree.  ``scopes[fd.params]`` is the function's own
    scope (a ``FunctionDef`` node itself maps to its *enclosing* scope);
    the first statement of a class body resolves to the class scope."""
    func_map: dict[int, cst.FunctionDef] = {}
    class_map: dict[int, cst.ClassDef] = {}
    for node, scope in scopes.items():
        if scope is None:
            continue
        if isinstance(node, cst.FunctionDef):
            own = scopes.get(node.params)
            if own is not None:
                func_map[id(own)] = node
        elif isinstance(node, cst.ClassDef) and isinstance(node.body, cst.IndentedBlock) and node.body.body:
            own = scopes.get(node.body.body[0])
            if own is not None:
                class_map.setdefault(id(own), node)
    return func_map, class_map


def _container_for_access(access: Any, func_map: dict, class_map: dict) -> cst.CSTNode | None:
    """The top-level def a name access happens in, or ``None`` for module level.

    The rule matches Python's actual visibility semantics:

    * the *outermost* function scope in the access chain is the container --
      an import there also covers nested functions;
    * an access directly in a class body resolves to the class itself
      (imports in a class body are visible to class-level code);
    * accesses on decorators, parameter defaults and annotations of
      top-level defs resolve to the global scope (LibCST models their
      runtime evaluation scope correctly), keeping imports at module level.
    """
    chain = _scope_chain(access.scope)
    for scope in reversed(chain):
        if isinstance(scope, cst_metadata.scope_provider.FunctionScope):
            return func_map.get(id(scope))
    if chain and isinstance(chain[-1], cst_metadata.scope_provider.ClassScope):
        return class_map.get(id(chain[-1]))
    return None


def _normalize_alias_commas(aliases: Sequence[cst.ImportAlias]) -> list[cst.ImportAlias]:
    """Make ``[a, b]`` render as ``import a, b`` (comma on all but the last)."""
    out: list[cst.ImportAlias] = []
    for i, alias in enumerate(aliases):
        if i < len(aliases) - 1:
            alias = alias.with_changes(
                comma=cst.Comma(whitespace_before=cst.SimpleWhitespace(""), whitespace_after=cst.SimpleWhitespace(" "))
            )
        else:
            alias = alias.with_changes(comma=cst.MaybeSentinel.DEFAULT)
        out.append(alias)
    return out


def _rebuild_import_statement(stmt: cst.SimpleStatementLine, keep: Sequence[_AliasEntry]) -> cst.SimpleStatementLine:
    """Rebuild ``stmt`` so it only contains the aliases in ``keep``."""
    imp = stmt.body[0]
    aliases = [e.alias for e in keep]
    if isinstance(imp, cst.Import):
        new_imp: cst.CSTNode = imp.with_changes(names=_normalize_alias_commas(aliases))
    else:
        # ImportFrom.lpar/rpar are single paren nodes (or None), not sequences
        new_imp = imp.with_changes(names=_normalize_alias_commas(aliases), lpar=None, rpar=None)
    return stmt.with_changes(body=[new_imp])


def _single_alias_statement(entry: _AliasEntry) -> cst.SimpleStatementLine:
    """A fresh ``import x`` / ``from m import n`` line for one alias."""
    alias = entry.alias.with_changes(comma=cst.MaybeSentinel.DEFAULT)
    if entry.kind == "import":
        small = entry.imp.with_changes(names=[alias])
    else:
        small = entry.imp.with_changes(names=[alias], lpar=None, rpar=None)
    return cst.SimpleStatementLine(body=[small])


def _is_docstring_statement(stmt: cst.BaseStatement) -> bool:
    return _DocstringStripper._is_docstring(stmt)


class _LazifyTransformer(cst.CSTTransformer):
    """Applies the lazify decision table to the tree."""

    def __init__(
        self,
        remove_stmts: set[int],
        partial: dict[int, list[_AliasEntry]],
        insertions: dict[int, list[_AliasEntry]],
    ) -> None:
        self._remove = remove_stmts
        self._partial = partial
        self._insertions = insertions

    def leave_SimpleStatementLine(
        self, original_node: cst.SimpleStatementLine, updated_node: cst.SimpleStatementLine
    ) -> cst.SimpleStatementLine | RemovalSentinel:
        oid = id(original_node)
        if oid in self._remove:
            return cst.RemoveFromParent()
        if oid in self._partial:
            return _rebuild_import_statement(updated_node, self._partial[oid])
        return updated_node

    def leave_IndentedBlock(
        self, original_node: cst.IndentedBlock, updated_node: cst.IndentedBlock
    ) -> cst.IndentedBlock:
        entries = self._insertions.get(id(original_node))
        if not entries:
            return updated_node
        body = list(updated_node.body)
        # dedupe against imports already present at the top of this body
        existing: set[tuple] = set()
        for stmt in body:
            if isinstance(stmt, cst.SimpleStatementLine):
                found = _entries_of_statement(stmt, None)
                if found:
                    existing.update(e.key for e in found)
        fresh = [e for e in entries if e.key not in existing]
        if not fresh:
            return updated_node
        new_stmts = [_single_alias_statement(e) for e in fresh]
        # insert right after the docstring (a docstring must stay first)
        pos = 1 if body and _is_docstring_statement(body[0]) else 0
        return updated_node.with_changes(body=tuple(body[:pos] + new_stmts + body[pos:]))


class _UnlazifyTransformer(cst.CSTTransformer):
    """Hoists function/class-body imports back to module level."""

    def __init__(self, hoisted: list[_AliasEntry], remove_stmts: set[int]) -> None:
        self._hoisted = hoisted
        self._remove = remove_stmts

    def leave_IndentedBlock(
        self, original_node: cst.IndentedBlock, updated_node: cst.IndentedBlock
    ) -> cst.IndentedBlock:
        if not any(id(s) in self._remove for s in original_node.body):
            return updated_node
        body: list[cst.BaseStatement] = []
        for orig, upd in zip(original_node.body, updated_node.body):
            if id(orig) in self._remove:
                continue
            body.append(upd)
        if not body:
            body = [cst.SimpleStatementLine(body=[cst.Pass()])]
        return updated_node.with_changes(body=tuple(body))

    def leave_Module(self, original_node: cst.Module, updated_node: cst.Module) -> cst.Module:
        existing: set[tuple] = set()
        for stmt in original_node.body:
            if isinstance(stmt, cst.SimpleStatementLine):
                found = _entries_of_statement(stmt, None)
                if found:
                    existing.update(e.key for e in found)
        fresh = [e for e in self._hoisted if e.key not in existing]
        if not fresh and not self._remove:
            return updated_node
        body = []
        for orig, upd in zip(original_node.body, updated_node.body):
            body.append(upd)
        # find insertion point: after docstring, after the top import run
        pos = 1 if body and _is_docstring_statement(body[0]) else 0
        end = pos
        while (
            end < len(body)
            and isinstance(body[end], cst.SimpleStatementLine)
            and _entries_of_statement(body[end], None)
        ):
            end += 1
        new_stmts = [_single_alias_statement(e) for e in fresh]
        # ``from __future__`` must remain before everything else
        future = [s for s in new_stmts if _is_future_stmt(s)]
        rest = [s for s in new_stmts if not _is_future_stmt(s)]
        body = body[:pos] + future + body[pos:end] + rest + body[end:]
        return updated_node.with_changes(body=tuple(body))


def _is_future_stmt(stmt: cst.SimpleStatementLine) -> bool:
    entries = _entries_of_statement(stmt, None)
    return bool(entries) and entries[0].kind == "from" and entries[0].module_str == "__future__"


class _SortImportsTransformer(cst.CSTTransformer):
    """Sorts each contiguous run of module-level import statements."""

    def __init__(self, sort_names: bool) -> None:
        self._sort_names = sort_names

    def _sort_key(self, stmt: cst.SimpleStatementLine) -> tuple:
        entries = _entries_of_statement(stmt, None) or []
        first = entries[0] if entries else None
        if first is None:
            return (2, "", "", "", ())
        is_future = first.kind == "from" and first.module_str == "__future__"
        module = first.module_str if first.kind == "from" else first.alias_str.split(".")[0]
        kind_order = 0 if first.kind == "import" else 1
        primary = (0 if is_future else 1, module.lower(), kind_order, module)
        names = tuple(sorted((e.alias_str + (f" as {e.asname_str}" if e.asname_str else "")).lower() for e in entries))
        return primary + (names,)

    def leave_Module(self, original_node: cst.Module, updated_node: cst.Module) -> cst.Module:
        body = list(updated_node.body)
        out: list[cst.BaseStatement] = []
        i = 0
        while i < len(body):
            stmt = body[i]
            if isinstance(stmt, cst.SimpleStatementLine) and _entries_of_statement(stmt, None):
                j = i
                run: list[cst.BaseStatement] = []
                while (
                    j < len(body)
                    and isinstance(body[j], cst.SimpleStatementLine)
                    and _entries_of_statement(body[j], None)
                ):
                    run.append(body[j])
                    j += 1
                if self._sort_names:
                    run = [self._sort_alias_names(s) for s in run]
                if len(run) > 1:
                    run = sorted(run, key=self._sort_key)
                out.extend(run)
                i = j
            else:
                out.append(stmt)
                i += 1
        return updated_node.with_changes(body=tuple(out))

    def _sort_alias_names(self, stmt: cst.SimpleStatementLine) -> cst.SimpleStatementLine:
        entries = _entries_of_statement(stmt, None)
        if not entries:
            return stmt
        ordered = sorted(entries, key=lambda e: (e.alias_str.lower(), e.asname_str or ""))
        return _rebuild_import_statement(stmt, ordered)


class _JoinDedupeTransformer(cst.CSTTransformer):
    """Merges duplicate imports and joins imports of the same module."""

    def leave_Module(self, original_node: cst.Module, updated_node: cst.Module) -> cst.Module:
        orig = list(original_node.body)

        def is_import(s: cst.BaseStatement) -> bool:
            return isinstance(s, cst.SimpleStatementLine) and bool(_entries_of_statement(s, None))

        groups: dict[tuple, list[_AliasEntry]] = {}
        first_pos: dict[tuple, int] = {}
        for i, stmt in enumerate(orig):
            if not is_import(stmt):
                continue
            entries = _entries_of_statement(stmt, None) or []
            gkey = self._group_key(entries[0])
            if gkey is None:
                continue  # unreachable: _group_key always returns a key
            groups.setdefault(gkey, []).extend(entries)
            first_pos.setdefault(gkey, i)

        rebuilt_at: dict[int, cst.SimpleStatementLine] = {}
        drop_positions: set[int] = set()
        for gkey, entries in groups.items():
            stmts_involved = {id(e.stmt) for e in entries}
            if len(stmts_involved) == 1 and len({e.key for e in entries}) == len(entries):
                continue  # single statement, no internal duplicates: nothing to do
            seen: set[tuple] = set()
            unique: list[_AliasEntry] = []
            for e in entries:
                if e.key not in seen:
                    seen.add(e.key)
                    unique.append(e)
            pos = first_pos[gkey]
            rebuilt_at[pos] = _rebuild_import_statement(orig[pos], unique)
            for i, stmt in enumerate(orig):
                if i != pos and is_import(stmt) and id(stmt) in stmts_involved:
                    drop_positions.add(i)

        if not rebuilt_at:
            return updated_node
        final: list[cst.BaseStatement] = []
        for i, (orig_stmt, upd_stmt) in enumerate(zip(orig, updated_node.body)):
            if i in rebuilt_at:
                final.append(rebuilt_at[i])
            elif i in drop_positions:
                continue
            else:
                final.append(upd_stmt)
        return updated_node.with_changes(body=tuple(final))

    @staticmethod
    def _group_key(entry: _AliasEntry) -> tuple:
        """Aliases that may be merged share a group key.

        ``from m import ...`` statements group by (relative dots, module);
        plain imports group by their full dotted module so that
        ``import x`` / ``import x as b`` merge into ``import x, x as b``.
        """
        if entry.kind == "from":
            return ("from", entry.relative, entry.module_str)
        return ("import", entry.alias_str)


class _UnusedImportsTransformer(cst.CSTTransformer):
    """Removes import aliases with zero references in their scope."""

    def __init__(self, remove_stmts: set[int], partial: dict[int, list[_AliasEntry]]) -> None:
        self._remove = remove_stmts
        self._partial = partial

    def leave_SimpleStatementLine(
        self, original_node: cst.SimpleStatementLine, updated_node: cst.SimpleStatementLine
    ) -> cst.SimpleStatementLine | RemovalSentinel:
        oid = id(original_node)
        if oid in self._remove:
            return cst.RemoveFromParent()
        if oid in self._partial:
            return _rebuild_import_statement(updated_node, self._partial[oid])
        return updated_node


def _dunder_all_names(tree: cst.Module) -> set[str]:
    """Names listed in a module-level ``__all__ = [...]`` / ``+= [...]``."""
    names: set[str] = set()
    for stmt in tree.body:
        if not isinstance(stmt, cst.SimpleStatementLine) or len(stmt.body) != 1:
            continue
        small = stmt.body[0]
        value = None
        if isinstance(small, cst.Assign) and len(small.targets) == 1:
            t = small.targets[0].target
            if isinstance(t, cst.Name) and t.value == "__all__":
                value = small.value
        elif isinstance(small, cst.AugAssign):
            t = small.target
            if isinstance(t, cst.Name) and t.value == "__all__" and isinstance(small.value, (cst.List, cst.Tuple)):
                value = small.value
        if isinstance(value, (cst.List, cst.Tuple, cst.Set)):
            for el in value.elements:
                if isinstance(el, (cst.Element, cst.DictElement)) and isinstance(el.value, cst.SimpleString):
                    try:
                        names.add(eval(el.value.value))  # literal string only
                    except Exception:
                        pass
    return names


def _scope_import_assignments(scopes: dict) -> dict[int, dict[str, list[Any]]]:
    """``id(scope)`` -> {assignment name -> [assignments]} for import bindings."""
    result: dict[int, dict[str, list[Any]]] = {}
    for scope in scopes.values():
        if scope is None:
            continue
        bucket = result.setdefault(id(scope), {})
        for assignment in scope.assignments:
            if isinstance(assignment, cst_metadata.scope_provider.ImportAssignment):
                bucket.setdefault(assignment.name, []).append(assignment)
    return result


# ---------------------------------------------------------------------------
# ImportHelper
# ---------------------------------------------------------------------------


class ImportHelper:
    """Analyse and rewrite the imports of a module, powered by LibCST's
    scope metadata (so usage analysis follows Python's actual name
    resolution, including attribute chains like ``os.path.join``).

    All methods accept ``code_or_file`` (source text or a file path), write
    the result back only when ``inplace=True`` is passed together with a
    file, and always return the new source as a string.
    """

    # -- lazify ---------------------------------------------------------------

    def lazify(self, code_or_file: str | os.PathLike | Any, *, inplace: bool = False) -> str:
        """Move module-level imports into the functions / classes that use
        them (lazy imports, cf. PEP 8's "Imports" note on deferring them).

        An import is only moved when *every* use of its bound names happens
        inside a top-level function or class:

        * uses on decorators, parameter defaults and annotations of
          top-level defs count as *module-level* uses (they are evaluated
          when the ``def`` itself executes) and keep the import at the top;
        * a name used at module level (constants, other statements) keeps
          the import at the top;
        * a name used in several functions gets a copy of the import in
          each of them;
        * imports used only inside a method move into that method (an
          import in a class body is *not* visible to methods, so this is
          the only correct placement);
        * unused imports are left alone (see :meth:`unused_imports_remover`);
        * ``import *`` and ``from __future__`` imports are never moved.

        Inserted imports land directly after the body's docstring and are
        deduplicated against imports the function already has.
        """
        source, _path = _resolve_source(code_or_file)
        wrapper = cst_metadata.MetadataWrapper(_parse(source))
        tree = wrapper.module
        scopes = dict(wrapper.resolve(cst_metadata.ScopeProvider))
        global_scope = next(s for s in scopes.values() if isinstance(s, cst_metadata.scope_provider.GlobalScope))
        registry = _ImportRegistry(tree, scopes)
        assignments_by_scope = _scope_import_assignments(scopes)
        global_assignments = assignments_by_scope.get(id(global_scope), {})
        func_map, class_map = _def_scope_maps(scopes)

        remove_stmts: set[int] = set()
        partial: dict[int, list[_AliasEntry]] = {}
        insertions: dict[int, list[_AliasEntry]] = {}
        stmt_entries: dict[int, list[_AliasEntry]] = {}

        for entry in registry.module_entries:
            if entry.kind == "from" and entry.module_str == "__future__":
                continue
            stmt_entries.setdefault(id(entry.stmt), []).append(entry)

        for stmt_id, entries in stmt_entries.items():
            moving: list[_AliasEntry] = []
            staying: list[_AliasEntry] = []
            for entry in entries:
                assignments = [a for key in entry.keys for a in global_assignments.get(key, [])]
                refs = [ref for a in assignments for ref in a.references]
                if not refs:
                    staying.append(entry)  # unused -> not this tool's business
                    continue
                containers: dict[int, cst.CSTNode] = {}
                module_level_use = False
                for ref in refs:
                    container = _container_for_access(ref, func_map, class_map)
                    if container is None:
                        module_level_use = True
                        break
                    if not isinstance(container.body, cst.IndentedBlock):
                        module_level_use = True  # one-line body: cannot host an import
                        break
                    containers[id(container)] = container
                if module_level_use:
                    staying.append(entry)
                else:
                    moving.append(entry)
                    for container in containers.values():
                        insertions.setdefault(id(container.body), []).append(entry)
            if not moving:
                continue
            if not staying:
                remove_stmts.add(stmt_id)
            else:
                partial[stmt_id] = staying

        out = tree.visit(_LazifyTransformer(remove_stmts, partial, insertions))
        return self._finish(out, source, code_or_file, inplace)

    # -- unlazify -------------------------------------------------------------

    def unlazify(self, code_or_file: str | os.PathLike | Any, *, inplace: bool = False) -> str:
        """Reverse :meth:`lazify`: hoist imports that sit directly in
        function/class bodies back to the module's top import block.

        Only *unconditional* imports are hoisted -- imports that already
        live at the top of a function body.  Imports nested inside ``if`` /
        ``try`` blocks within a function are conditional and are left in
        place.  Duplicates (against module-level imports or each other) are
        dropped; ``from __future__`` imports end up before everything else.
        A function left with an empty body gets a ``pass``.
        """
        source, _path = _resolve_source(code_or_file)
        tree = _parse(source)
        scopes = dict(cst_metadata.MetadataWrapper(tree).resolve(cst_metadata.ScopeProvider))
        registry = _ImportRegistry(tree, scopes)

        hoisted: list[_AliasEntry] = []
        remove_stmts: set[int] = set()
        for stmt_id, entries in registry.function_entries.items():
            if stmt_id not in registry.direct_stmt_ids:
                continue  # conditional import (inside if/try/...): leave it alone
            for entry in entries:
                if entry.kind == "from" and entry.module_str == "__future__":
                    continue
                hoisted.append(entry)
            remove_stmts.add(stmt_id)
        out = tree.visit(_UnlazifyTransformer(hoisted, remove_stmts))
        return self._finish(out, source, code_or_file, inplace)

    # -- sorter ---------------------------------------------------------------

    def sorter(self, code_or_file: str | os.PathLike | Any, *, sort_names: bool = False, inplace: bool = False) -> str:
        """Sort each contiguous run of module-level import statements.

        ``from __future__`` imports are pinned to the front of their run;
        everything else is ordered case-insensitively by module name, with
        plain ``import x`` before ``from x import ...`` for the same module.
        Statements keep their own leading comments and blank lines.
        Pass ``sort_names=True`` to also sort the imported names inside
        each ``from x import a, b`` statement.

        Only contiguous runs are reordered (import blocks in the middle of
        a file are sorted in place), so statement order *between* blocks --
        and therefore any ``if TYPE_CHECKING:`` style conditional imports --
        is never changed.
        """
        source, _path = _resolve_source(code_or_file)
        tree = _parse(source)
        out = tree.visit(_SortImportsTransformer(sort_names=sort_names))
        return self._finish(out, source, code_or_file, inplace)

    # -- joiner + deduper -----------------------------------------------------

    def joiner_deduper(self, code_or_file: str | os.PathLike | Any, *, inplace: bool = False) -> str:
        """Join and deduplicate module-level imports.

        * multiple ``from x import ...`` statements with the same module
          (and the same relative-dot count) merge into one statement;
        * exact duplicate aliases (same module, same name, same ``as``)
          are dropped, including duplicates *within* one statement;
        * several ``import x as a`` / ``import x as b`` statements for the
          same module merge into one ``import x as a, x as b`` line;
        * plain ``import x`` duplicates collapse to one statement.

        Merged statements take the position of the first member;
        ``import *`` is never merged.  Comments attached to *removed*
        duplicate statements disappear with them.
        """
        source, _path = _resolve_source(code_or_file)
        tree = _parse(source)
        out = tree.visit(_JoinDedupeTransformer())
        return self._finish(out, source, code_or_file, inplace)

    # -- unused imports -------------------------------------------------------

    def unused_imports_remover(
        self,
        code_or_file: str | os.PathLike | Any,
        *,
        keep: Iterable[str] = (),
        respect_dunder_all: bool = True,
        inplace: bool = False,
    ) -> str:
        """Remove import aliases that nothing in their scope references.

        Works at module level *and* inside functions/classes (leftovers of
        :meth:`lazify`).  Usage is determined from scope metadata, so names
        only referenced in comments are correctly considered unused, while
        attribute chains (``os.path.join``) correctly count as uses.

        Safety valves:

        * ``from x import *`` can never be verified and is always kept;
        * ``from __future__`` imports are always kept;
        * names listed in a module-level ``__all__`` are kept unless
          ``respect_dunder_all=False``;
        * ``keep`` lists additional binding names to preserve.
        """
        source, _path = _resolve_source(code_or_file)
        wrapper = cst_metadata.MetadataWrapper(_parse(source))
        tree = wrapper.module
        scopes = dict(wrapper.resolve(cst_metadata.ScopeProvider))
        registry = _ImportRegistry(tree, scopes)
        assignments_by_scope = _scope_import_assignments(scopes)
        keep_names = set(keep)
        if respect_dunder_all:
            keep_names |= _dunder_all_names(tree)

        remove_stmts: set[int] = set()
        partial: dict[int, list[_AliasEntry]] = {}
        all_entries: list[_AliasEntry] = list(registry.module_entries)
        for entries in registry.function_entries.values():
            all_entries.extend(entries)

        stmt_entries: dict[int, list[_AliasEntry]] = {}
        for entry in all_entries:
            if entry.kind == "from" and entry.module_str == "__future__":
                continue
            if entry.binding in keep_names:
                continue
            stmt_entries.setdefault(id(entry.stmt), []).append(entry)

        for stmt_id, entries in stmt_entries.items():
            scope = registry.scope_of(entries[0].stmt)
            scope_assignments = assignments_by_scope.get(id(scope), {}) if scope is not None else {}
            surviving: list[_AliasEntry] = []
            for entry in entries:
                assignments = [a for key in entry.keys for a in scope_assignments.get(key, [])]
                refs = [ref for a in assignments for ref in a.references]
                if refs:
                    surviving.append(entry)
            if len(surviving) == len(entries):
                continue
            if not surviving:
                remove_stmts.add(stmt_id)
            else:
                partial[stmt_id] = surviving

        out = tree.visit(_UnusedImportsTransformer(remove_stmts, partial))
        return self._finish(out, source, code_or_file, inplace)

    # -- shared output helper ---------------------------------------------------

    def _finish(
        self,
        tree: cst.Module,
        original: str,
        code_or_file: str | os.PathLike | Any,
        inplace: bool,
    ) -> str:
        code = _render(tree, original)
        if inplace:
            _maybe_write_back(code_or_file, code)
        return code


def _maybe_write_back(code_or_file: str | os.PathLike | Any, code: str) -> None:
    """Write ``code`` back when ``code_or_file`` was a real file path."""
    try:
        path: str | None
        if isinstance(code_or_file, (os.PathLike, pathlib.Path)):
            path = os.fspath(code_or_file)
        elif isinstance(code_or_file, str) and os.path.isfile(code_or_file):
            path = code_or_file
        else:
            path = None
    except (TypeError, ValueError):
        path = None
    if path is not None and os.path.isfile(path):
        _write_file(path, code)


# ---------------------------------------------------------------------------
# CodeFormatter
# ---------------------------------------------------------------------------


def _iter_child_nodes(node: cst.CSTNode) -> Iterator[cst.CSTNode]:
    for field in dataclasses.fields(node):  # type: ignore[arg-type]
        value = getattr(node, field.name, None)
        if value is None or isinstance(value, cst.MaybeSentinel):
            continue
        if isinstance(value, cst.CSTNode):
            yield value
        elif isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, cst.CSTNode):
                    yield item


def _multiline_state(node: cst.CSTNode) -> tuple[bool, bool]:
    """``(is_multiline, has_comment)`` for a collection/call node.

    A node is multiline when any bracket-internal whitespace is a
    :class:`libcst.ParenthesizedWhitespace`; comments are carried by the
    ``TrailingWhitespace`` first line of such nodes.
    """
    multiline = False
    has_comment = False

    def scan(n: cst.CSTNode) -> None:
        nonlocal multiline, has_comment
        if isinstance(n, cst.ParenthesizedWhitespace):
            multiline = True
            if n.first_line.comment is not None:
                has_comment = True
            for el in n.empty_lines:
                if el.comment is not None:
                    has_comment = True
        if isinstance(n, cst.EmptyLine) and n.comment is not None:
            has_comment = True
        for child in _iter_child_nodes(n):
            scan(child)

    scan(node)
    return multiline, has_comment


_SP = cst.SimpleWhitespace


class _CollapseTransformer(cst.CSTTransformer):
    """Collapses multi-line dict/list/set/tuple/call literals onto one line.

    Collections that contain comments inside their brackets are left alone
    (collapsing would silently delete the comment).
    """

    def _fix_elements(self, elements: Sequence[Any], *, is_tuple: bool) -> list[Any]:
        out: list[Any] = []
        last = len(elements) - 1
        for i, el in enumerate(elements):
            comma = getattr(el, "comma", None)
            if comma is not None and not isinstance(comma, cst.MaybeSentinel):
                if i < last:
                    el = el.with_changes(comma=comma.with_changes(whitespace_after=_SP(" ")))
                elif not is_tuple or len(elements) == 1:
                    # drop the trailing comma (tuples must keep their only comma!)
                    el = el.with_changes(comma=cst.MaybeSentinel.DEFAULT)
                else:
                    el = el.with_changes(comma=comma.with_changes(whitespace_after=_SP(" ")))
            if isinstance(el, cst.DictElement):
                el = el.with_changes(
                    whitespace_before_colon=_SP(""),
                    whitespace_after_colon=_SP(" "),
                )
            out.append(el)
        return out

    def _collapse(self, node: Any) -> Any:
        multiline, has_comment = _multiline_state(node)
        if not multiline or has_comment:
            return node
        elements = list(node.elements)
        is_tuple = isinstance(node, cst.Tuple)
        new = node.with_changes(elements=tuple(self._fix_elements(elements, is_tuple=is_tuple)))
        closer = getattr(new, "rbrace", None) or getattr(new, "rbracket", None)
        if closer is not None:
            new = new.with_changes(**{_BRACKET_FIELDS[type(closer)]: closer.with_changes(whitespace_before=_SP(""))})
        opener = getattr(new, "lbrace", None) or getattr(new, "lbracket", None)
        if opener is not None:
            new = new.with_changes(**{_BRACKET_FIELDS[type(opener)]: opener.with_changes(whitespace_after=_SP(""))})
        lpar = list(getattr(new, "lpar", ()) or ())
        rpar = list(getattr(new, "rpar", ()) or ())
        if lpar:
            lpar[-1] = lpar[-1].with_changes(whitespace_after=_SP(""))
            new = new.with_changes(lpar=lpar)
        if rpar:
            rpar[-1] = rpar[-1].with_changes(whitespace_before=_SP(""))
            new = new.with_changes(rpar=rpar)
        return new

    def leave_Dict(self, original_node: cst.Dict, updated_node: cst.Dict) -> cst.Dict:
        return self._collapse(updated_node)

    def leave_List(self, original_node: cst.List, updated_node: cst.List) -> cst.List:
        return self._collapse(updated_node)

    def leave_Set(self, original_node: cst.Set, updated_node: cst.Set) -> cst.Set:
        return self._collapse(updated_node)

    def leave_Tuple(self, original_node: cst.Tuple, updated_node: cst.Tuple) -> cst.Tuple:
        if not updated_node.lpar:
            # implicit tuple: has no brackets, cannot be multiline
            return updated_node
        return self._collapse(updated_node)

    def leave_Call(self, original_node: cst.Call, updated_node: cst.Call) -> cst.Call:
        multiline, has_comment = _multiline_state(updated_node)
        if not multiline or has_comment:
            return updated_node
        args = self._fix_elements(list(updated_node.args), is_tuple=False)
        lpar = list(updated_node.lpar)
        rpar = list(updated_node.rpar)
        if lpar:
            lpar[-1] = lpar[-1].with_changes(whitespace_after=_SP(""))
        if rpar:
            rpar[-1] = rpar[-1].with_changes(whitespace_before=_SP(""))
        return updated_node.with_changes(
            args=args,
            lpar=lpar,
            rpar=rpar,
            # for a plain call the newline after ``(`` lives here
            whitespace_before_args=_SP(""),
        )


# field names that hold the bracket nodes, keyed by bracket node class
_BRACKET_FIELDS: dict[type, str] = {
    cst.LeftCurlyBrace: "lbrace",
    cst.RightCurlyBrace: "rbrace",
    cst.LeftSquareBracket: "lbracket",
    cst.RightSquareBracket: "rbracket",
    cst.LeftParen: "lpar",
    cst.RightParen: "rpar",
}


class _OneLineFunctionTransformer(cst.CSTTransformer):
    """Rewrites short function defs as one-liners and collapses multiline
    signatures (``def f(\\n a,\\n b,\\n):`` -> ``def f(a, b):``)."""

    def leave_Parameters(self, original_node: cst.Parameters, updated_node: cst.Parameters) -> cst.Parameters:
        groups = []
        for field in ("posonly_params", "params", "kwonly_params"):
            group = list(getattr(updated_node, field))
            if group:
                groups.append((field, group))
        singles = [p for p in (updated_node.star_arg, updated_node.star_kwarg) if isinstance(p, cst.Param)]
        # figure out the very last param of the whole signature
        all_params = [p for _, g in groups for p in g] + singles
        last_id = id(all_params[-1]) if all_params else None
        for field, group in groups:
            updated_node = updated_node.with_changes(**{
                field: [self._fix_param(p, is_last=id(p) == last_id) for p in group]
            })
        if isinstance(updated_node.star_arg, cst.Param):
            updated_node = updated_node.with_changes(
                star_arg=self._fix_param(updated_node.star_arg, is_last=id(updated_node.star_arg) == last_id)
            )
        if isinstance(updated_node.star_kwarg, cst.Param):
            updated_node = updated_node.with_changes(
                star_kwarg=self._fix_param(updated_node.star_kwarg, is_last=id(updated_node.star_kwarg) == last_id)
            )
        return updated_node

    @staticmethod
    def _fix_param(p: cst.Param, *, is_last: bool) -> cst.Param:
        comma = p.comma
        if comma is None or isinstance(comma, cst.MaybeSentinel):
            return p
        if is_last:
            return p.with_changes(comma=cst.MaybeSentinel.DEFAULT)
        return p.with_changes(comma=comma.with_changes(whitespace_after=_SP(" ")))

    def leave_FunctionDef(self, original_node: cst.FunctionDef, updated_node: cst.FunctionDef) -> cst.FunctionDef:
        # collapse a multi-line signature: the newline after ``(`` lives in
        # ``whitespace_before_params``
        if isinstance(updated_node.whitespace_before_params, cst.ParenthesizedWhitespace):
            updated_node = updated_node.with_changes(whitespace_before_params=_SP(""))
        body = updated_node.body
        if (
            isinstance(body, cst.IndentedBlock)
            and len(body.body) == 1
            and isinstance(body.body[0], cst.SimpleStatementLine)
            and len(body.body[0].body) == 1
            and not _is_docstring_statement(body.body[0])
        ):
            small = body.body[0].body[0]
            if not isinstance(
                small,
                (
                    cst.Return,
                    cst.Expr,
                    cst.Pass,
                    cst.Raise,
                    cst.Assign,
                    cst.AnnAssign,
                    cst.AugAssign,
                    cst.Import,
                    cst.ImportFrom,
                    cst.Del,
                    cst.Global,
                    cst.Nonlocal,
                    cst.Assert,
                    cst.Break,
                    cst.Continue,
                ),
            ):
                return updated_node
            suite = cst.SimpleStatementSuite(
                body=[small.with_changes(semicolon=cst.MaybeSentinel.DEFAULT)],
                leading_whitespace=_SP(" "),
            )
            return updated_node.with_changes(body=suite)
        return updated_node


class _CodeSortTransformer(cst.CSTTransformer):
    """Reorders the module body: docstring -> __future__ -> imports ->
    constants -> classes -> functions -> everything else (original order)."""

    def leave_Module(self, original_node: cst.Module, updated_node: cst.Module) -> cst.Module:
        body = list(updated_node.body)
        if not body:
            return updated_node
        doc: list[cst.BaseStatement] = []
        future: list[cst.BaseStatement] = []
        imports: list[cst.BaseStatement] = []
        consts: list[cst.BaseStatement] = []
        classes: list[cst.BaseStatement] = []
        functions: list[cst.BaseStatement] = []
        rest: list[cst.BaseStatement] = []

        if _is_docstring_statement(body[0]):
            doc.append(body[0])
            body = body[1:]

        for stmt in body:
            if isinstance(stmt, cst.SimpleStatementLine):
                entries = _entries_of_statement(stmt, None)
                if entries:
                    if entries[0].kind == "from" and entries[0].module_str == "__future__":
                        future.append(stmt)
                    else:
                        imports.append(stmt)
                    continue
                small = stmt.body[0] if len(stmt.body) == 1 else None
                if isinstance(small, (cst.Assign, cst.AnnAssign)):
                    consts.append(stmt)
                    continue
                rest.append(stmt)
            elif isinstance(stmt, cst.ClassDef):
                classes.append(stmt)
            elif isinstance(stmt, cst.FunctionDef):
                functions.append(stmt)
            else:
                rest.append(stmt)

        # ``if __name__ == "__main__"`` and friends should stay at the very
        # end, so ``rest`` is appended last in original order.
        ordered = doc + future + imports + consts + classes + functions + rest
        return updated_node.with_changes(body=tuple(ordered))


class CodeFormatter:
    """Whitespace-preserving reformatting built on LibCST.

    Both methods accept ``code_or_file`` and return the new source
    (files are rewritten only with ``inplace=True``).
    """

    def custom_formatter(
        self,
        code_or_file: str | os.PathLike | Any,
        *,
        collapse_literals: bool = True,
        one_line_defs: bool = True,
        inplace: bool = False,
    ) -> str:
        """Compact "custom" formatting:

        * every multi-line ``dict`` / ``list`` / ``set`` / ``tuple`` / call
          literal is collapsed onto a single line
          (``[\\n 1,\\n 2,\\n]`` -> ``[1, 2]``);
        * short function definitions become one-liners
          (``def f():\\n    return 1`` -> ``def f(): return 1``) and
          multi-line signatures are joined onto one line.

        Collections containing comments inside their brackets are *not*
        collapsed -- joining the lines would delete the comment.  A
        one-element tuple keeps its trailing comma.  Everything else
        (indentation, blank lines, comments) is preserved byte-for-byte.
        """
        source, _path = _resolve_source(code_or_file)
        tree = _parse(source)
        if collapse_literals:
            tree = tree.visit(_CollapseTransformer())
        if one_line_defs:
            tree = tree.visit(_OneLineFunctionTransformer())
        return self._finish(tree, source, code_or_file, inplace)

    def code_sorter(self, code_or_file: str | os.PathLike | Any, *, inplace: bool = False) -> str:
        """Reorder module-level statements into: module docstring,
        ``__future__`` imports, other imports, constants (module-level
        assignments), classes, functions, and finally everything else in
        its original order (``if __name__ == ...`` blocks, ad-hoc code).

        Within each group the original order is kept.  Only top-level
        statements move; function bodies are untouched.

        Note: like any statement reordering this can change behaviour when
        later statements depend on earlier ones (e.g. a constant used by a
        class default).  It is intended for declarative-style modules.
        """
        source, _path = _resolve_source(code_or_file)
        tree = _parse(source)
        out = tree.visit(_CodeSortTransformer())
        return self._finish(out, source, code_or_file, inplace)

    def _finish(self, tree: cst.Module, original: str, code_or_file: Any, inplace: bool) -> str:
        code = _render(tree, original)
        if inplace:
            _maybe_write_back(code_or_file, code)
        return code


# ---------------------------------------------------------------------------
# Annotator
# ---------------------------------------------------------------------------


_BUILTIN_CONSTRUCTORS: dict[str, str] = {
    "int": "int",
    "float": "float",
    "str": "str",
    "bool": "bool",
    "bytes": "bytes",
    "complex": "complex",
    "list": "list",
    "set": "set",
    "dict": "dict",
    "tuple": "tuple",
    "frozenset": "frozenset",
    "bytearray": "bytearray",
    "range": "range",
    "type": "type",
}

_KNOWN_CALL_RETURNS: dict[str, str] = {
    "len": "int",
    "print": "None",
    "sorted": "list",
    "open": "TextIO",
    "enumerate": "enumerate",
    "reversed": "reversed",
    "iter": "Iterator",
    "sum": "int",
    "min": "int",
    "max": "int",
    "abs": "int",
    "round": "int",
    "input": "str",
    "repr": "str",
    "ascii": "str",
    "format": "str",
    "id": "int",
    "hash": "int",
    "isinstance": "bool",
    "issubclass": "bool",
    "callable": "bool",
    "any": "bool",
    "all": "bool",
    "next": "Any",
}

_STR_METHOD_RETURNS: dict[str, str] = {
    "split": "list[str]",
    "rsplit": "list[str]",
    "splitlines": "list[str]",
    "strip": "str",
    "lstrip": "str",
    "rstrip": "str",
    "upper": "str",
    "lower": "str",
    "title": "str",
    "capitalize": "str",
    "casefold": "str",
    "replace": "str",
    "join": "str",
    "format": "str",
    "center": "str",
    "ljust": "str",
    "rjust": "str",
    "zfill": "str",
    "removeprefix": "str",
    "removesuffix": "str",
    "expandtabs": "str",
}

_LIST_METHOD_RETURNS: dict[str, str] = {
    "append": "None",
    "extend": "None",
    "insert": "None",
    "remove": "None",
    "pop": "Any",
    "clear": "None",
    "sort": "None",
    "reverse": "None",
    "count": "int",
    "index": "int",
    "copy": "list",
}


class _Inference:
    """Syntactic (heuristic!) type inference over a LibCST tree.

    This is *not* a type checker: it propagates literal/constructor types
    through assignments, understands a handful of builtins and methods,
    and uses call sites for parameter types.  Only confident inferences
    are returned; anything ambiguous yields ``None``.
    """

    def __init__(self, tree: cst.Module) -> None:
        self.tree = tree
        # (scope_key, name) -> type string; scope_key None = module scope
        self.types: dict[tuple[Any, str], str] = {}
        # (scope_key, name) of targets that already carry an annotation
        self.annotated: set[tuple[Any, str]] = set()
        # function name -> {"node": fd, "params": [...], "returns": [value nodes]}
        self.functions: dict[str, cst.FunctionDef] = {}
        # module-level call sites: func name -> list of (param_name, inferred_type)
        self.param_hints: dict[str, dict[str, str]] = {}
        self.return_types: dict[str, str | None] = {}
        self._module_classes: set[str] = set()
        # names bound via ``global``/``nonlocal`` statements: annotating an
        # assignment to them is a SyntaxError in function scopes
        self.declared_bound_names: set[str] = set()
        self._collect()

    # -- collection ---------------------------------------------------------

    def _collect(self) -> None:
        self._collect_scope(self.tree.body, None)
        for name, fd in self.functions.items():
            self._infer_function_return(name, fd)
        self._collect_call_sites()

    def _collect_scope(self, stmts: Sequence[cst.BaseStatement], scope: Any) -> None:
        for stmt in stmts:
            self._collect_statement(stmt, scope)

    def _collect_statement(self, stmt: cst.BaseStatement, scope: Any) -> None:
        if isinstance(stmt, cst.SimpleStatementLine):
            for small in stmt.body:
                self._collect_small(small, scope)
        elif isinstance(stmt, cst.ClassDef):
            if scope is None:
                self._module_classes.add(stmt.name.value)
            if isinstance(stmt.body, cst.IndentedBlock):
                self._collect_scope(stmt.body.body, (stmt, scope))
        elif isinstance(stmt, cst.FunctionDef):
            if scope is None:
                self.functions[stmt.name.value] = stmt
            if isinstance(stmt.body, cst.IndentedBlock):
                self._collect_scope(stmt.body.body, (stmt, scope))
        elif isinstance(stmt, (cst.If, cst.While, cst.For, cst.With, cst.Try, cst.TryStar, cst.Match)):
            for field in ("body", "orelse", "finalbody", "handlers", "cases"):
                val = getattr(stmt, field, None)
                if val is None:
                    continue
                children = val if isinstance(val, (list, tuple)) else [val]
                for child in children:
                    if isinstance(child, cst.BaseStatement):
                        self._collect_statement(child, scope)
                    elif isinstance(child, cst.CSTNode):
                        inner = getattr(child, "body", None)
                        if isinstance(inner, (list, tuple)):
                            self._collect_scope(inner, scope)

    def _collect_small(self, small: cst.BaseSmallStatement, scope: Any) -> None:
        if isinstance(small, (cst.Global, cst.Nonlocal)):
            self.declared_bound_names.update(n.name.value for n in small.names)
            return
        if isinstance(small, cst.AnnAssign) and isinstance(small.target, cst.Name):
            t = _expression_to_str(small.annotation.annotation)
            if t:
                self.types[(scope, small.target.value)] = t
                self.annotated.add((scope, small.target.value))
        elif isinstance(small, cst.Assign):
            for target in small.targets:
                if isinstance(target.target, cst.Name):
                    inferred = self._infer(small.value, scope)
                    if inferred:
                        self.types[(scope, target.target.value)] = inferred

    # -- inference ----------------------------------------------------------

    def lookup(self, name: str, scope: Any) -> str | None:
        if scope is not None:
            found = self.types.get((scope, name))
            if found:
                return found
            # also check enclosing scopes up to module level
            cur = scope
            while cur is not None:
                found = self.types.get((cur, name))
                if found:
                    return found
                cur = cur[1] if isinstance(cur, tuple) else None
        return self.types.get((None, name))

    def _infer(self, node: cst.BaseExpression | None, scope: Any) -> str | None:
        if node is None:
            return None
        if isinstance(node, cst.Integer):
            return "int"
        if isinstance(node, cst.Float):
            return "float"
        if isinstance(node, cst.Imaginary):
            return "complex"
        if isinstance(node, cst.SimpleString):
            return "bytes" if node.value[:1].lower() == "b" else "str"
        if isinstance(node, cst.FormattedString):
            return "str"
        if isinstance(node, cst.Name):
            if node.value in ("True", "False"):
                return "bool"
            if node.value == "None":
                return "None"
            return self.lookup(node.value, scope)
        if isinstance(node, cst.UnaryOperation):
            if isinstance(node.operator, cst.Not):
                return "bool"
            return self._infer(node.expression, scope)
        if isinstance(node, cst.BinaryOperation):
            left = self._infer(node.left, scope)
            right = self._infer(node.right, scope)
            if isinstance(node.operator, cst.Add):
                # ``str + <anything>`` is a str; int/float mixing widens to float
                if left == "str" or right == "str":
                    return "str"
            if left and right:
                if left == right:
                    return left
                if {left, right} <= {"int", "float"}:
                    return "float"
            return None
        if isinstance(node, cst.Comparison):
            return "bool"
        if isinstance(node, cst.BooleanOperation):
            return None
        if isinstance(node, cst.IfExp):
            a, b = self._infer(node.body, scope), self._infer(node.orelse, scope)
            return a if a and a == b else None
        if isinstance(node, cst.NamedExpr):
            return self._infer(node.value, scope)
        if isinstance(node, cst.ListComp):
            return f"list[{self._infer(node.elt, scope) or 'Any'}]"
        if isinstance(node, cst.SetComp):
            return f"set[{self._infer(node.elt, scope) or 'Any'}]"
        if isinstance(node, cst.DictComp):
            k = self._infer(node.key, scope) or "Any"
            v = self._infer(node.value, scope) or "Any"
            return f"dict[{k}, {v}]"
        if isinstance(node, cst.List):
            inner = {self._infer(e.value, scope) for e in node.elements if isinstance(e, cst.Element)}
            inner.discard(None)
            return f"list[{next(iter(inner))}]" if len(inner) == 1 else "list"
        if isinstance(node, cst.Set):
            inner = {self._infer(e.value, scope) for e in node.elements if isinstance(e, cst.Element)}
            inner.discard(None)
            return f"set[{next(iter(inner))}]" if len(inner) == 1 else "set"
        if isinstance(node, cst.Dict):
            keys = {self._infer(e.key, scope) for e in node.elements if isinstance(e, cst.DictElement)}
            vals = {self._infer(e.value, scope) for e in node.elements if isinstance(e, cst.DictElement)}
            keys.discard(None)
            vals.discard(None)
            if len(keys) == 1 and len(vals) == 1:
                return f"dict[{next(iter(keys))}, {next(iter(vals))}]"
            return "dict"
        if isinstance(node, cst.Tuple):
            inner = {self._infer(e.value, scope) for e in node.elements if isinstance(e, cst.Element)}
            inner.discard(None)
            return f"tuple[{next(iter(inner))}]" if len(inner) == 1 else "tuple"
        if isinstance(node, cst.Call):
            return self._infer_call(node, scope)
        if isinstance(node, cst.Subscript):
            base = node.value
            if isinstance(base, cst.Name):
                base_type = self.lookup(base.value, scope)
                if base_type:
                    inner = _subscript_inner(base_type)
                    if inner:
                        return inner
                elif base.value in ("os", "sys"):
                    return None
            return None
        if isinstance(node, (cst.Await, cst.Lambda, cst.Yield)):
            return None
        if isinstance(node, cst.ConcatenatedString):
            return "str"
        return None

    def _infer_call(self, node: cst.Call, scope: Any) -> str | None:
        func = node.func
        if isinstance(func, cst.Name):
            name = func.value
            if name in _BUILTIN_CONSTRUCTORS:
                return _BUILTIN_CONSTRUCTORS[name]
            if name in _KNOWN_CALL_RETURNS:
                return _KNOWN_CALL_RETURNS[name]
            if name in self._module_classes:
                return name
            if name in self.functions and name in self.return_types:
                return self.return_types[name]
            return None
        if isinstance(func, cst.Attribute):
            method = func.attr.value
            base = self._infer(func.value, scope)
            if base == "str" or (base is None and isinstance(func.value, cst.SimpleString)):
                return _STR_METHOD_RETURNS.get(method)
            if base and base.startswith(("list[", "list")):
                return _LIST_METHOD_RETURNS.get(method)
            if base and base.startswith(("dict[", "dict")):
                return {
                    "keys": "Any",
                    "values": "Any",
                    "items": "Any",
                    "get": "Any",
                    "pop": "Any",
                    "setdefault": "Any",
                    "update": "None",
                    "clear": "None",
                    "copy": "dict",
                }.get(method)
            if base and base.startswith(("set[", "set")):
                return {
                    "add": "None",
                    "remove": "None",
                    "discard": "None",
                    "pop": "Any",
                    "clear": "None",
                    "copy": "set",
                    "union": "set",
                    "intersection": "set",
                }.get(method)
            if isinstance(func.value, cst.Name) and method == "join":
                return "str"
            if isinstance(func.value, cst.SimpleString) and method in _STR_METHOD_RETURNS:
                return _STR_METHOD_RETURNS[method]
        return None

    def _infer_function_return(self, name: str, fd: cst.FunctionDef) -> None:
        if not isinstance(fd.body, cst.IndentedBlock):
            self.return_types[name] = None
            return
        has_yield = False
        found: set[str] = set()
        has_bare_return = False

        def scan(stmts: Sequence[cst.BaseStatement]) -> None:
            nonlocal has_yield, has_bare_return
            for stmt in stmts:
                if isinstance(stmt, cst.SimpleStatementLine):
                    for small in stmt.body:
                        if isinstance(small, cst.Expr) and isinstance(small.value, cst.Yield):
                            has_yield = True  # covers ``yield x`` and ``yield from x``
                        if isinstance(small, cst.Return):
                            if small.value is None:
                                has_bare_return = True
                            else:
                                inferred = self._infer(small.value, (fd, None))
                                found.add(inferred if inferred else "?")
                elif isinstance(stmt, (cst.If, cst.While, cst.For, cst.With, cst.Try, cst.TryStar, cst.Match)):
                    for field in ("body", "orelse", "finalbody", "handlers", "cases"):
                        val = getattr(stmt, field, None)
                        if val is None:
                            continue
                        children = val if isinstance(val, (list, tuple)) else [val]
                        for child in children:
                            if isinstance(child, cst.BaseStatement):
                                scan([child])
                            elif isinstance(child, cst.CSTNode):
                                inner = getattr(child, "body", None)
                                if isinstance(inner, (list, tuple)):
                                    scan(inner)
                # nested FunctionDefs are not scanned: their returns are not ours

        scan(fd.body.body)
        if has_yield:
            self.return_types[name] = None
        elif not found:
            self.return_types[name] = "None"  # falls off the end
        elif "?" in found or len(found) > 1:
            self.return_types[name] = None  # mixed/unknown: refuse to guess
        else:
            self.return_types[name] = next(iter(found))

    def _collect_call_sites(self) -> None:
        hints: dict[str, dict[str, list[str]]] = {}
        for stmt in self.tree.body:
            if not isinstance(stmt, cst.SimpleStatementLine):
                continue
            for small in stmt.body:
                expr = small.value if isinstance(small, (cst.Expr, cst.Assign, cst.AnnAssign, cst.Return)) else None
                for call in self._iter_calls(expr):
                    if not isinstance(call.func, cst.Name):
                        continue
                    fname = call.func.value
                    fd = self.functions.get(fname)
                    if fd is None:
                        continue
                    params = [p for p in fd.params.params if p.star == ""]
                    if not params:
                        continue
                    bucket = hints.setdefault(fname, {p.name.value: [] for p in params})
                    for i, arg in enumerate(call.args):
                        if arg.keyword is not None or arg.star or i >= len(params):
                            continue
                        inferred = self._infer(arg.value, None)
                        if inferred:
                            bucket[params[i].name.value].append(inferred)
        for fname, bucket in hints.items():
            self.param_hints[fname] = {
                pname: types[0] for pname, types in bucket.items() if types and len(set(types)) == 1
            }

    @staticmethod
    def _iter_calls(node: cst.BaseExpression | None) -> Iterator[cst.Call]:
        if node is None:
            return
        stack = [node]
        while stack:
            cur = stack.pop()
            if isinstance(cur, cst.Call):
                yield cur
            for child in _iter_child_nodes(cur):
                stack.append(child)


def _subscript_inner(type_str: str) -> str | None:
    """Element type when indexing a value of ``type_str``: ``list[int]`` ->
    ``int``, ``dict[str, int]`` -> ``int``.  Heterogeneous tuples and
    unknown types yield ``None``."""
    if "[" not in type_str or not type_str.endswith("]"):
        return None
    base = type_str[: type_str.find("[")]
    inner = type_str[type_str.find("[") + 1 : -1].strip()
    if not inner:
        return None
    if "," in inner:
        if base.startswith("dict"):
            return inner.split(",")[-1].strip()
        return None  # tuple[int, str]: which element? refuse to guess
    return inner


def _expression_to_str(node: cst.BaseExpression) -> str | None:
    """Serialise a single expression node back to source text."""
    try:
        line = cst.SimpleStatementLine(body=[cst.Expr(value=node)])
        module = cst.Module(header=(), body=(line,), footer=())
        code = module.code.strip()
        return code or None
    except Exception:
        return None


class _ApplyAnnotationsTransformer(cst.CSTTransformer):
    """Applies one pass of planned annotations to the tree."""

    def __init__(
        self,
        assign_types: dict[int, str],
        return_types: dict[int, str],
        param_types: dict[int, dict[str, str]],
    ) -> None:
        self._assign_types = assign_types
        self._return_types = return_types
        self._param_types = param_types
        self._current_function: list[int] = []

    def visit_FunctionDef(self, node: cst.FunctionDef) -> None:
        self._current_function.append(id(node))

    def leave_FunctionDef(self, original_node: cst.FunctionDef, updated_node: cst.FunctionDef) -> cst.FunctionDef:
        self._current_function.pop()
        ret = self._return_types.get(id(original_node))
        if ret is not None and updated_node.returns is None:
            updated_node = updated_node.with_changes(returns=cst.Annotation(cst.parse_expression(ret)))
        return updated_node

    def leave_Param(self, original_node: cst.Param, updated_node: cst.Param) -> cst.Param:
        if updated_node.annotation is not None or updated_node.star:
            return updated_node
        if not self._current_function:
            return updated_node
        hints = self._param_types.get(self._current_function[-1], {})
        t = hints.get(original_node.name.value)
        if t is None:
            return updated_node
        return updated_node.with_changes(annotation=cst.Annotation(cst.parse_expression(t)))

    def leave_SimpleStatementLine(
        self, original_node: cst.SimpleStatementLine, updated_node: cst.SimpleStatementLine
    ) -> cst.SimpleStatementLine:
        t = self._assign_types.get(id(original_node))
        if t is None or len(updated_node.body) != 1:
            return updated_node
        small = updated_node.body[0]
        if not isinstance(small, cst.Assign) or len(small.targets) != 1:
            return updated_node
        target = small.targets[0]
        if not isinstance(target.target, cst.Name):
            return updated_node
        ann = cst.AnnAssign(
            target=target.target,
            annotation=cst.Annotation(cst.parse_expression(t)),
            value=small.value,
            equal=cst.AssignEqual(
                whitespace_before=target.whitespace_before_equal or _SP(" "),
                whitespace_after=target.whitespace_after_equal or _SP(" "),
            ),
        )
        return updated_node.with_changes(body=[ann])


class _StripAnnotationsTransformer(cst.CSTTransformer):
    """Removes all type annotations: param annotations, return annotations,
    and ``AnnAssign`` (variable annotations).  Bare declarations
    (``x: int`` with no value) are removed entirely."""

    def leave_FunctionDef(self, original_node: cst.FunctionDef, updated_node: cst.FunctionDef) -> cst.FunctionDef:
        return updated_node.with_changes(returns=None)

    def leave_Param(self, original_node: cst.Param, updated_node: cst.Param) -> cst.Param:
        return updated_node.with_changes(annotation=None)

    def leave_SimpleStatementLine(
        self, original_node: cst.SimpleStatementLine, updated_node: cst.SimpleStatementLine
    ) -> cst.SimpleStatementLine | RemovalSentinel:
        if len(updated_node.body) != 1:
            return updated_node
        small = updated_node.body[0]
        if isinstance(small, cst.AnnAssign):
            if small.value is None:
                return cst.RemoveFromParent()  # bare declaration: drop it
            target = small.target
            assign = cst.Assign(
                targets=[
                    cst.AssignTarget(
                        target=target,
                        whitespace_before_equal=small.equal.whitespace_before if small.equal else _SP(" "),
                        whitespace_after_equal=small.equal.whitespace_after if small.equal else _SP(" "),
                    )
                ],
                value=small.value,
            )
            return updated_node.with_changes(body=[assign])
        return updated_node


class Annotator:
    """Heuristic type-annotation tooling.

    :meth:`annotate` runs up to ``passes`` inference rounds (default 6);
    each round re-parses the previous round's output, so annotations added
    early (``x: int = 1``) propagate through later statements (``y = x``,
    ``z = y + 1``) in subsequent rounds.  With ``fresh=True`` all existing
    annotations are stripped first.

    The inference is syntactic and conservative: literals, collection
    literals, builtin constructors, a table of common builtin/method return
    types, expression propagation through annotated variables, function
    return types from their ``return`` statements, and parameter types from
    module-level call sites passing literals.  Anything ambiguous is left
    un-annotated -- this never guesses.  It is a convenience, not a type
    checker; run ``mypy``/``pyright`` afterwards as usual.
    """

    def annotate(
        self,
        code_or_file: str | os.PathLike | Any,
        *,
        passes: int = 6,
        fresh: bool = False,
        annotate_params: bool = True,
        annotate_returns: bool = True,
        inplace: bool = False,
    ) -> str:
        """Annotate variables, function returns and parameters.

        Parameters are only annotated when *every* module-level call site
        passes the same inferable literal type.  Returns are annotated only
        when all ``return`` statements agree (or the function only returns
        ``None`` / falls off the end); generators are skipped.  Existing
        annotations are respected unless ``fresh=True``.
        """
        source, _path = _resolve_source(code_or_file)
        if fresh:
            source = self._strip(source)
        current = source
        for _ in range(max(0, passes)):
            tree = _parse(current)
            inference = _Inference(tree)
            assign_types: dict[int, str] = {}
            return_types: dict[int, str] = {}
            param_types: dict[int, dict[str, str]] = {}

            # variable annotations: module level, class level, function level
            for scope_key, stmts in _iter_scopes(tree):
                for stmt in stmts:
                    if isinstance(stmt, cst.SimpleStatementLine) and len(stmt.body) == 1:
                        small = stmt.body[0]
                        if (
                            isinstance(small, cst.Assign)
                            and len(small.targets) == 1
                            and isinstance(small.targets[0].target, cst.Name)
                        ):
                            name = small.targets[0].target.value
                            if (scope_key, name) in inference.annotated:
                                continue  # already carries an annotation
                            if scope_key is not None and name in inference.declared_bound_names:
                                continue  # ``global``/``nonlocal``: not annotatable
                            inferred = inference._infer(small.value, scope_key)
                            if inferred:
                                assign_types[id(stmt)] = inferred

            if annotate_returns:
                for name, fd in inference.functions.items():
                    t = inference.return_types.get(name)
                    if t and fd.returns is None and not _is_dunder(name):
                        return_types[id(fd)] = t

            if annotate_params:
                for name, fd in inference.functions.items():
                    hints = inference.param_hints.get(name, {})
                    if hints and not _is_dunder(name):
                        param_types[id(fd)] = hints

            if not (assign_types or return_types or param_types):
                break  # fixpoint reached
            transformer = _ApplyAnnotationsTransformer(assign_types, return_types, param_types)
            tree = tree.visit(transformer)
            current = _render(tree, current)
        if inplace:
            _maybe_write_back(code_or_file, current)
        return current

    def unnotate(self, code_or_file: str | os.PathLike | Any, *, inplace: bool = False) -> str:
        """Strip all type annotations: parameter annotations, return
        annotations and variable annotations (``AnnAssign`` -> plain
        ``Assign``).  Bare declarations without a value (``x: int``) are
        removed entirely.  Type *aliases* (``type X = ...`` statements) and
        ``TypeVar`` assignments are left alone.
        """
        source, _path = _resolve_source(code_or_file)
        return self._strip(source, inplace=inplace, code_or_file=code_or_file)

    def _strip(self, source: str, *, inplace: bool = False, code_or_file: Any = None) -> str:
        tree = _parse(source)
        out = tree.visit(_StripAnnotationsTransformer())
        code = _render(out, source)
        if inplace and code_or_file is not None:
            _maybe_write_back(code_or_file, code)
        return code


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _iter_scopes(tree: cst.Module) -> Iterator[tuple[Any, Sequence[cst.BaseStatement]]]:
    """Yield ``(scope_key, statements)`` for the module and every
    class/function body, in document order.  ``scope_key`` is ``None`` for
    module level and ``(def_node, parent_scope)`` otherwise -- matching the
    keys used by :class:`_Inference`."""

    def walk(stmts: Sequence[cst.BaseStatement], scope: Any) -> Iterator[tuple[Any, Sequence[cst.BaseStatement]]]:
        yield scope, stmts
        for stmt in stmts:
            if isinstance(stmt, (cst.ClassDef, cst.FunctionDef)) and isinstance(stmt.body, cst.IndentedBlock):
                yield from walk(stmt.body.body, (stmt, scope))
            elif isinstance(stmt, (cst.If, cst.While, cst.For, cst.With, cst.Try, cst.TryStar, cst.Match)):
                for field in ("body", "orelse", "finalbody", "handlers", "cases"):
                    val = getattr(stmt, field, None)
                    if val is None:
                        continue
                    children = val if isinstance(val, (list, tuple)) else [val]
                    for child in children:
                        if isinstance(child, (cst.If, cst.While, cst.For, cst.With, cst.Try, cst.TryStar)):
                            yield from walk([child], scope)
                        elif hasattr(child, "body") and isinstance(child.body, (list, tuple)):
                            yield from walk(child.body, scope)

    yield from walk(tree.body, None)


# ---------------------------------------------------------------------------
# ArgHelper
# ---------------------------------------------------------------------------

_DEFAULT_WATCH_PARAMS = (
    "path",
    "file",
    "filename",
    "filepath",
    "dst",
    "out",
    "output",
    "target",
    "dest",
)


class _ShortFlagsTransformer(cst.CSTTransformer):
    """Adds short flags to argparse/click/typer option definitions.

    Matching calls:

    * argparse: ``<anything>.add_argument("--long", ...)``
    * click:    ``click.option("--long", ...)`` (decorator form included)
    * typer:    ``typer.Option(..., "--long", ...)`` (also inside
      ``Annotated[..., typer.Option(...)]``)

    A short flag is the first unused letter of the long name, lower-cased;
    ``-h`` is always reserved for ``--help``.  Used letters are collected
    module-wide (case-insensitive) so generated shorts never collide with
    existing ones.  Existing shorts are never touched.
    """

    ADD_ARGUMENT = "add_argument"
    CLICK_OPTION = "option"
    TYPER_OPTION = "Option"

    def __init__(self, only: str | None = None) -> None:
        self._used: set[str] = set("h")
        self._only = only

    # -- helpers -------------------------------------------------------------

    def _classify(self, node: cst.Call) -> str | None:
        func = node.func
        kind = None
        if isinstance(func, cst.Attribute):
            if func.attr.value == self.ADD_ARGUMENT:
                kind = "argparse"
            elif func.attr.value == self.CLICK_OPTION and _dotted(func.value) == "click":
                kind = "click"
            elif func.attr.value == self.TYPER_OPTION and _dotted(func.value) == "typer":
                kind = "typer"
        if kind is not None and self._only is not None and kind != self._only:
            return None
        return kind

    @staticmethod
    def _positional_strings(node: cst.Call) -> list[cst.Arg]:
        return [a for a in node.args if a.keyword is None and a.star == "" and isinstance(a.value, cst.SimpleString)]

    def _existing_short(self, node: cst.Call) -> str | None:
        for a in self._positional_strings(node):
            value = a.value.value.strip("'\"")  # type: ignore[index]
            if value.startswith("-") and not value.startswith("--") and len(value) == 2:
                return value[1]
        return None

    def _long_names(self, node: cst.Call) -> list[str]:
        out = []
        for a in self._positional_strings(node):
            value = a.value.value.strip("'\"")  # type: ignore[index]
            if value.startswith("--"):
                out.append(value)
        return out

    def _pick_letter(self, long_name: str) -> str | None:
        for ch in long_name.lstrip("-"):
            ch = ch.lower()
            if ch == "-" or not ch.isalpha() or ch in self._used:
                continue
            return ch
        return None

    # -- transform ---------------------------------------------------------------

    def scan(self, tree: cst.Module) -> None:
        """Pre-scan the whole tree so every already-used short letter is
        known before any call is rewritten (transformer visit/leave
        interleave, so a lazy scan during ``leave`` would be incomplete)."""
        stack: list[cst.CSTNode] = [tree]
        while stack:
            node = stack.pop()
            if isinstance(node, cst.Call):
                short = self._existing_short(node)
                if short:
                    self._used.add(short.lower())
            for child in _iter_child_nodes(node):
                stack.append(child)

    def leave_Call(self, original_node: cst.Call, updated_node: cst.Call) -> cst.Call:
        kind = self._classify(updated_node)
        if kind is None:
            return updated_node
        longs = self._long_names(updated_node)
        if not longs or self._existing_short(updated_node) is not None:
            return updated_node
        letter = self._pick_letter(longs[0])
        if letter is None:
            return updated_node
        self._used.add(letter)
        new_arg = cst.Arg(value=cst.SimpleString(f'"-{letter}"'))
        args = list(updated_node.args)
        if kind == "typer":
            # in typer the first positional is often the *default value*;
            # flags must come after it -> insert before the first ``--`` arg
            insert_at = len(args)
            for i, a in enumerate(args):
                if (
                    a.keyword is None
                    and a.star == ""
                    and isinstance(a.value, cst.SimpleString)
                    and a.value.value.strip("'\"").startswith("--")
                ):
                    insert_at = i
                    break
            args.insert(insert_at, new_arg)
        else:
            args.insert(0, new_arg)
        return updated_node.with_changes(args=args)


_ANSI_RESET = "\x1b[0m"
_ANSI_HEADER = "\x1b[1;36m"  # bold cyan: --- a/file +++ b/file
_ANSI_HUNK = "\x1b[1;35m"  # bold magenta: @@ ... @@
_ANSI_REMOVED = "\x1b[31m"  # red
_ANSI_ADDED = "\x1b[32m"  # green
_ANSI_META = "\x1b[2m"  # dim: "\ No newline at end of file"


class ArgHelper:
    """Surgery on CLI-ish source code and pretty diff output.

    All transforming methods follow the usual conventions: ``code_or_file``
    in, new source out, file rewritten only with ``inplace=True``.
    """

    # -- short flags ----------------------------------------------------------

    def add_short_flags(
        self,
        code_or_file: str | os.PathLike | Any,
        *,
        frameworks: str = "auto",
        inplace: bool = False,
    ) -> str:
        """Give every long-only CLI flag a short form.

        Frameworks are auto-detected from the call shapes (``argparse``'s
        ``add_argument``, ``click.option``, ``typer.Option``); restrict to
        one by passing ``frameworks="argparse" | "click" | "typer"``.

        Rules: ``--verbose`` gains ``-v``; ``--count`` gains ``-c``; the
        first letter that is not already taken module-wide wins; ``-h`` is
        reserved; flags that already have a short form are left alone; for
        typer the short is inserted *after* a default value (typer reads the
        first positional as the default, so ``typer.Option("d", "-n",
        "--name")`` stays valid).
        """
        source, _path = _resolve_source(code_or_file)
        tree = _parse(source)
        only = None
        if frameworks != "auto":
            wanted = frameworks.strip().lower()
            allowed = {"argparse": "argparse", "click": "click", "typer": "typer"}
            if wanted not in allowed:
                raise CodeUtilsError(f"unknown framework {frameworks!r}; use auto/argparse/click/typer")
            only = allowed[wanted]
        transformer = _ShortFlagsTransformer(only=only)
        transformer.scan(tree)
        out = tree.visit(transformer)
        return self._finish(out, source, code_or_file, inplace)

    # -- diff colouring ---------------------------------------------------------

    def colorify_diff(
        self,
        diff_or_old: str,
        new: str | None = None,
        *,
        colorize: bool | None = None,
        fromfile: str = "a",
        tofile: str = "b",
    ) -> str:
        """Return a unified diff with ANSI colours -- ready for a ``--diff``
        CLI flag.

        Two modes:

        * ``colorify_diff(text)``: ``text`` is already a unified diff
          (as produced by ``difflib.unified_diff`` or ``git diff``);
          it is colourised as-is.
        * ``colorify_diff(old, new)``: the unified diff of the two sources
          is computed first, then colourised.

        Colours: file headers bold cyan, ``@@`` hunk headers bold magenta,
        removed lines red, added lines green, meta lines dim.  Pass
        ``colorize=False`` for plain output, or leave ``None`` to
        auto-detect a TTY (plain when piped).
        """
        if new is None:
            text = diff_or_old
            if not _looks_like_diff(text):
                raise CodeUtilsError(
                    "colorify_diff(): single-argument mode expects a unified diff "
                    "(lines starting with ---/+++/@@/-/+); pass (old, new) to diff two sources"
                )
        else:
            a = diff_or_old.splitlines(keepends=True)
            b = new.splitlines(keepends=True)
            text = "".join(difflib.unified_diff(a, b, fromfile=fromfile, tofile=tofile))
        if colorize is None:
            colorize = sys.stdout.isatty()
        if not colorize:
            return text
        out_lines = []
        for line in text.splitlines(keepends=True):
            plain = line.rstrip("\n")
            ending = line[len(plain) :]
            if plain.startswith(("---", "+++")):
                colored = _ANSI_HEADER + plain + _ANSI_RESET
            elif plain.startswith("@@"):
                colored = _ANSI_HUNK + plain + _ANSI_RESET
            elif plain.startswith("-"):
                colored = _ANSI_REMOVED + plain + _ANSI_RESET
            elif plain.startswith("+"):
                colored = _ANSI_ADDED + plain + _ANSI_RESET
            elif plain.startswith("\\"):
                colored = _ANSI_META + plain + _ANSI_RESET
            else:
                colored = plain
            out_lines.append(colored + ending)
        return "".join(out_lines)

    # -- cache / undo / backup support -------------------------------------------

    def add_cache_support(
        self,
        code_or_file: str | os.PathLike | Any,
        *,
        functions: Iterable[str] | str | None = None,
        maxsize: int | None = None,
        inplace: bool = False,
    ) -> str:
        """Inject memoisation support: a ``from functools import lru_cache
        as _codeutils_cache`` import and ``@_codeutils_cache`` decorators.

        Which functions get decorated:

        * ``functions=None``: every function whose leading comments contain
          a ``# codeutils: cache`` marker;
        * ``functions=["name", ...]``: the named functions;
        * ``functions="all"``: every top-level function.

        Pass ``maxsize=`` to decorate with ``@_codeutils_cache(maxsize=N)``
        instead of the bare decorator.  Functions already carrying the
        decorator are skipped, and the import is only injected once.
        """
        source, _path = _resolve_source(code_or_file)
        tree = _parse(source)
        targets = self._select_functions(tree, functions, "cache")
        decorator = self._cache_decorator(maxsize)
        need_import = "_codeutils_cache" not in source
        out = tree.visit(_DecoratorInjector(targets, decorator))
        if need_import:
            out = _inject_after_imports(out, ["from functools import lru_cache as _codeutils_cache\n"])
        return self._finish(out, source, code_or_file, inplace)

    def add_undo_support(
        self,
        code_or_file: str | os.PathLike | Any,
        *,
        functions: Iterable[str] | str | None = None,
        watch_params: Sequence[str] = _DEFAULT_WATCH_PARAMS,
        inplace: bool = False,
    ) -> str:
        """Inject an undo framework for file-writing functions.

        Adds a module-level ``_codeutils_undo_stack``, an ``_codeutils_undo()``
        function (rolls back the last N undoable calls) and a
        ``@_codeutils_undoable`` decorator.  A decorated function snapshots
        the files passed in its *watch parameters* (by default parameters
        named path/file/filename/filepath/dst/out/output/target/dest --
        configurable via ``watch_params``) before running; on success the
        rollback is pushed onto the stack, on exception it is applied
        immediately and the error re-raised.

        Function selection works like :meth:`add_cache_support`
        (``# codeutils: undo`` marker, explicit names, or ``"all"``).
        """
        source, _path = _resolve_source(code_or_file)
        tree = _parse(source)
        targets = self._select_functions(tree, functions, "undo")
        watch = tuple(dict.fromkeys(watch_params))
        helper_src = _UNDO_HELPER_TEMPLATE.format(watch=repr(watch))
        decorator = cst.Decorator(decorator=cst.Name("_codeutils_undoable"))
        out = tree.visit(_DecoratorInjector(targets, decorator))
        if "_codeutils_undo_stack" not in source:
            out = _inject_after_imports(out, [helper_src], separate=True)
        return self._finish(out, source, code_or_file, inplace)

    def add_backup_support(
        self,
        code_or_file: str | os.PathLike | Any,
        *,
        functions: Iterable[str] | str | None = None,
        suffix: str = ".bak",
        inplace: bool = False,
    ) -> str:
        """Inject a ``.bak`` backup layer for file-writing functions.

        Adds ``_codeutils_backup(path)`` (copies an existing file to
        ``path + suffix`` with ``shutil.copy2``) and a
        ``@_codeutils_backup_writes`` decorator that backs up the files
        passed in the function's watch parameters before every call.

        Function selection works like :meth:`add_cache_support`
        (``# codeutils: backup`` marker, explicit names, or ``"all"``).
        """
        source, _path = _resolve_source(code_or_file)
        tree = _parse(source)
        targets = self._select_functions(tree, functions, "backup")
        helper_src = _BACKUP_HELPER_TEMPLATE.format(suffix=repr(suffix), watch=repr(_DEFAULT_WATCH_PARAMS))
        decorator = cst.Decorator(decorator=cst.Name("_codeutils_backup_writes"))
        out = tree.visit(_DecoratorInjector(targets, decorator))
        if "_codeutils_backup" not in source:
            out = _inject_after_imports(out, [helper_src], separate=True)
        return self._finish(out, source, code_or_file, inplace)

    # -- internals --------------------------------------------------------------

    def _finish(self, tree: cst.Module, original: str, code_or_file: Any, inplace: bool) -> str:
        code = _render(tree, original)
        if inplace:
            _maybe_write_back(code_or_file, code)
        return code

    @staticmethod
    def _cache_decorator(maxsize: int | None) -> cst.Decorator:
        if maxsize is None:
            return cst.Decorator(decorator=cst.Name("_codeutils_cache"))
        return cst.Decorator(
            decorator=cst.Call(
                func=cst.Name("_codeutils_cache"),
                args=[
                    cst.Arg(
                        keyword=cst.Name("maxsize"),
                        value=cst.Integer(value=str(maxsize)),
                        equal=cst.AssignEqual(
                            whitespace_before=_SP(""),
                            whitespace_after=_SP(""),
                        ),
                    )
                ],
            )
        )

    @staticmethod
    def _select_functions(tree: cst.Module, functions: Iterable[str] | str | None, marker: str) -> set[int]:
        """Resolve the ``functions`` argument to a set of FunctionDef node ids."""
        names: set[str] | None = None
        all_defs = False
        if isinstance(functions, str):
            if functions.strip().lower() in ("all", "*"):
                all_defs = True
            else:
                names = {functions}
        elif functions is not None:
            names = set(functions)

        selected: set[int] = set()
        for stmt in tree.body:
            if not isinstance(stmt, cst.FunctionDef):
                continue
            if all_defs:
                selected.add(id(stmt))
                continue
            if names is not None and stmt.name.value in names:
                selected.add(id(stmt))
                continue
            if names is None:
                if _has_marker(stmt.leading_lines, marker):
                    selected.add(id(stmt))
                    continue
        if not selected and names is None and tree.body and isinstance(tree.body[0], cst.FunctionDef):
            # a marker above the *first* statement lives in Module.header
            if _has_marker(tree.header, marker):
                selected.add(id(tree.body[0]))
        return selected


def _has_marker(lines: Sequence[cst.EmptyLine], marker: str) -> bool:
    wanted = f"codeutils: {marker}"
    for line in lines:
        if line.comment is not None and _comment_body(line.comment.value) == wanted:
            return True
    return False


def _decorator_name(decorator: cst.Decorator) -> str:
    """``@_x`` -> ``_x``; ``@_x(...)`` -> ``_x`` (for duplicate checks)."""
    inner = decorator.decorator
    if isinstance(inner, cst.Call):
        inner = inner.func
    return _dotted(inner)


class _DecoratorInjector(cst.CSTTransformer):
    """Adds one decorator to the selected FunctionDefs (appended last)."""

    def __init__(self, targets: set[int], decorator: cst.Decorator) -> None:
        self._targets = targets
        self._decorator = decorator

    def leave_FunctionDef(self, original_node: cst.FunctionDef, updated_node: cst.FunctionDef) -> cst.FunctionDef:
        if id(original_node) not in self._targets:
            return updated_node
        wanted = _decorator_name(self._decorator)
        for existing in updated_node.decorators:
            if _decorator_name(existing) == wanted:
                return updated_node  # already decorated
        return updated_node.with_changes(decorators=[*updated_node.decorators, self._decorator])


def _looks_like_diff(text: str) -> bool:
    lines = text.splitlines()
    if not lines:
        return False
    interesting = [l for l in lines if l.startswith(("---", "+++", "@@", "-", "+", "diff "))]
    if any(l.startswith(("---", "+++", "@@", "diff ")) for l in lines):
        return True
    return len(interesting) >= 2


def _inject_after_imports(tree: cst.Module, sources: Sequence[str], *, separate: bool = False) -> cst.Module:
    """Splice the statements of each ``sources`` snippet into the module,
    right after its top import block (or after the docstring).  With
    ``separate=True`` the injected block is preceded by two blank lines,
    PEP 8 function-spacing style."""
    extra_stmts: list[cst.BaseStatement] = []
    for src in sources:
        parsed = _parse(src)
        extra_stmts.extend(parsed.body)
    body = list(tree.body)
    pos = 1 if body and _is_docstring_statement(body[0]) else 0
    end = pos
    while end < len(body) and isinstance(body[end], cst.SimpleStatementLine) and _entries_of_statement(body[end], None):
        end += 1
    if separate and extra_stmts and body[:end]:
        first = extra_stmts[0]
        if isinstance(first, cst.BaseStatement) and hasattr(first, "leading_lines"):
            blanks = [cst.EmptyLine(indent=cst.SimpleWhitespace(value="")) for _ in range(2)]
            extra_stmts[0] = first.with_changes(leading_lines=(*blanks, *getattr(first, "leading_lines", ())))
    return tree.with_changes(body=tuple(body[:end] + extra_stmts + body[end:]))


_UNDO_HELPER_TEMPLATE = '''_codeutils_undo_stack = []


def _codeutils_undo(n: int = 1) -> int:
    """Roll back the last ``n`` undoable calls (most recent first)."""
    for _ in range(min(n, len(_codeutils_undo_stack))):
        _codeutils_undo_stack.pop()()
    return len(_codeutils_undo_stack)


def _codeutils_undoable(fn):
    """Decorate ``fn`` so writes to its watch params become undoable."""
    import functools
    import inspect
    import pathlib

    watch = {watch}

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        bound = inspect.signature(fn).bind(*args, **kwargs)
        before = {{}}
        for name in watch:
            value = bound.arguments.get(name)
            if value is None:
                continue
            path = pathlib.Path(value)
            if path.is_file():
                before[name] = (path, path.read_bytes())
        try:
            result = fn(*args, **kwargs)
        except BaseException:
            for _, (path, data) in before.items():
                path.write_bytes(data)
            raise
        if before:
            snapshot = dict(before)

            def _rollback(snapshot=snapshot):
                for _, (path, data) in snapshot.items():
                    path.write_bytes(data)

            _codeutils_undo_stack.append(_rollback)
        return result

    return wrapper
'''

_BACKUP_HELPER_TEMPLATE = '''def _codeutils_backup(path, suffix={suffix}):
    """Copy ``path`` to ``path + suffix`` (shutil.copy2); returns the backup
    path, or None when ``path`` does not exist."""
    import pathlib
    import shutil

    path = pathlib.Path(path)
    if not path.is_file():
        return None
    backup = path.with_name(path.name + suffix)
    shutil.copy2(path, backup)
    return backup


def _codeutils_backup_writes(fn):
    """Decorate ``fn`` so files passed in its watch params are backed up
    (``<name>.bak``) before every call."""
    import functools
    import inspect
    import pathlib
    import shutil

    watch = {watch}

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        bound = inspect.signature(fn).bind(*args, **kwargs)
        for name in watch:
            value = bound.arguments.get(name)
            if value is None:
                continue
            path = pathlib.Path(value)
            if path.is_file():
                shutil.copy2(path, path.with_name(path.name + ".bak"))
        return fn(*args, **kwargs)

    return wrapper
'''


# ---------------------------------------------------------------------------
# RunParallel
# ---------------------------------------------------------------------------


def _cu_call_safe(pair: tuple) -> Any:
    """Worker wrapper used when ``return_exceptions=True``: run ``func(item)``
    and return the exception instance instead of raising it."""
    func, item = pair
    try:
        return func(item)
    except Exception as exc:  # noqa: BLE001 - deliberately captured
        return exc


_MP_POOL_METHODS = frozenset({"apply_async", "map", "starmap", "imap", "imap_unordered", "map_async", "starmap_async"})
_CF_METHODS = {"cf.process", "cf.thread", "cf.interpreter", "cf.processpool", "cf.threadpool"}
_METHOD_ALIASES = {
    "process": "cf.process",
    "process_pool": "cf.process",
    "cf.processpool": "cf.process",
    "processpool": "cf.process",
    "thread": "cf.thread",
    "thread_pool": "cf.thread",
    "cf.threadpool": "cf.thread",
    "threadpool": "cf.thread",
    "interpreter": "cf.interpreter",
    "cf.interpreterpool": "cf.interpreter",
    "interpreterpool": "cf.interpreter",
    "mp": "imap",
    "mp.pool": "map",
    "pool": "map",
    "cf": "cf.process",
}


class RunParallel:
    """Run a callable over many inputs through a choice of parallel backends.

    Parameters of :meth:`run_Parallel`:

    ``func``
        Callable applied to every item.  For the ``starmap``-style methods
        each item must be a *tuple* that is unpacked into ``func(*item)``;
        everywhere else each item is passed as ``func(item)``.
    ``filex``
        The inputs -- typically file paths.  A string is treated as a glob
        pattern (``"data/*.json"``) and expanded; any other iterable is
        used as-is.
    ``method``
        One of:

        * ``multiprocessing.Pool``: ``"apply_async"``, ``"map"``,
          ``"starmap"``, ``"imap"``, ``"imap_unordered"``,
          ``"map_async"``, ``"starmap_async"``;
        * ``concurrent.futures``: ``"cf.process"`` (ProcessPoolExecutor),
          ``"cf.thread"`` (ThreadPoolExecutor), ``"cf.interpreter"``
          (InterpreterPoolExecutor, Python 3.14+; a clear error is raised
          on older interpreters).
    ``jobs``
        Worker count (clamped to at least 1).

    Other keyword arguments: ``chunksize`` (default 1), ``as_iterator``
        (keep the lazy iterator of ``imap``/executor-map instead of
        collecting a list), ``return_exceptions`` (return exception objects
        per item instead of raising -- unsupported with the starmap
        variants), ``initializer``/``initargs`` (pool workers only) and
        ``timeout`` (applied to ``*.get()`` waits).

    Results keep input order for every method except ``imap_unordered``.
    ``func`` (and its module) must be importable by worker processes --
    define it at module top level, not in a REPL or a closure.

    joblib is deliberately *not* supported: the standard library covers
    every backend here.
    """

    def __init__(self, *, jobs: int = 4, method: str = "imap") -> None:
        self.jobs = jobs
        self.method = method

    @classmethod
    def methods(cls) -> list[str]:
        """All supported method names."""
        return sorted(_MP_POOL_METHODS | set(_CF_METHODS))

    def run_Parallel(
        self,
        func: Callable,
        filex: Iterable[Any] | str,
        method: str | None = None,
        jobs: int | None = None,
        *,
        chunksize: int | None = None,
        as_iterator: bool = False,
        return_exceptions: bool = False,
        initializer: Callable | None = None,
        initargs: tuple = (),
        timeout: float | None = None,
    ) -> Any:
        """Apply ``func`` to every element of ``filex`` in parallel.

        Returns a list (or an iterator when ``as_iterator=True`` for the
        streaming methods).  See the class docstring for the semantics of
        every argument.
        """
        method = (method or self.method).strip().lower()
        method = _METHOD_ALIASES.get(method, method)
        jobs = max(1, self.jobs if jobs is None else jobs)
        chunksize = max(1, 1 if chunksize is None else chunksize)

        items = self._expand_filex(filex)
        if not items and not as_iterator:
            return []

        if method in _MP_POOL_METHODS:
            result = self._run_pool(
                func,
                items,
                method,
                jobs,
                chunksize,
                return_exceptions,
                initializer,
                initargs,
                timeout,
            )
        elif method in _CF_METHODS:
            result = self._run_executor(
                func,
                items,
                method,
                jobs,
                chunksize,
                return_exceptions,
                initializer,
                initargs,
            )
        else:
            raise CodeUtilsError(f"unknown method {method!r}; supported: {', '.join(self.methods())}")
        if as_iterator or not hasattr(result, "__iter__"):
            return result
        return list(result)

    # -- backends -----------------------------------------------------------

    def _run_pool(
        self,
        func: Callable,
        items: list,
        method: str,
        jobs: int,
        chunksize: int,
        return_exceptions: bool,
        initializer: Callable | None,
        initargs: tuple,
        timeout: float | None,
    ) -> Any:
        if return_exceptions and method.startswith("starmap"):
            raise CodeUtilsError("return_exceptions is not supported with starmap-style methods")
        # a ``with Pool(...)`` block *terminates* the pool on exit, which
        # would kill pending async results and lazy imap iterators; manage
        # the pool lifetime manually instead (close + join keeps results
        # retrievable and lets workers finish cleanly).
        pool = Pool(processes=jobs, initializer=initializer, initargs=initargs)
        lazy: Iterator[Any] | None = None
        try:
            if method == "apply_async":
                asyncs = [pool.apply_async(func, (item,)) for item in items]
                results = []
                for a in asyncs:
                    try:
                        results.append(a.get(timeout=timeout))
                    except Exception as exc:  # noqa: BLE001
                        if return_exceptions:
                            results.append(exc)
                        else:
                            raise
                return results
            if method == "map":
                if return_exceptions:
                    return list(pool.map(_cu_call_safe, [(func, i) for i in items], chunksize))
                return pool.map(func, items, chunksize)
            if method == "starmap":
                return pool.starmap(func, [self._as_tuple(i) for i in items], chunksize)
            if method in ("imap", "imap_unordered"):
                source = [(func, i) for i in items] if return_exceptions else items
                call = _cu_call_safe if return_exceptions else func
                lazy = (
                    pool.imap(call, source, chunksize)
                    if method == "imap"
                    else pool.imap_unordered(call, source, chunksize)
                )
                # the generator takes ownership of the pool
                return self._lazy_pool_iter(pool, lazy)
            if method == "map_async":
                source = [(func, i) for i in items] if return_exceptions else items
                call = _cu_call_safe if return_exceptions else func
                result = pool.map_async(call, source, chunksize)
                pool.close()
                pool.join()
                return _PoolAsyncResult(result, timeout)
            if method == "starmap_async":
                result = pool.starmap_async(func, [self._as_tuple(i) for i in items], chunksize)
                pool.close()
                pool.join()
                return _PoolAsyncResult(result, timeout)
        finally:
            if lazy is None:  # the lazy generator closes the pool itself
                pool.close()
                pool.join()
        raise CodeUtilsError(f"unhandled pool method {method!r}")  # pragma: no cover

    @staticmethod
    def _lazy_pool_iter(pool: Pool, lazy: Iterable[Any]) -> Iterator[Any]:
        """Yield from a lazy pool result, closing the pool afterwards."""
        try:
            yield from lazy
        finally:
            pool.close()
            pool.join()

    def _run_executor(
        self,
        func: Callable,
        items: list,
        method: str,
        jobs: int,
        chunksize: int,
        return_exceptions: bool,
        initializer: Callable | None,
        initargs: tuple,
    ) -> Any:
        import concurrent.futures as cf

        if method == "cf.interpreter":
            executor_cls = getattr(cf, "InterpreterPoolExecutor", None)
            if executor_cls is None:
                raise CodeUtilsError(
                    "cf.interpreter needs concurrent.futures.InterpreterPoolExecutor "
                    "(Python 3.14+); this interpreter is " + sys.version.split()[0]
                )
        elif method == "cf.thread":
            executor_cls = ThreadPoolExecutor
        else:
            executor_cls = ProcessPoolExecutor
        if initializer is not None and method == "cf.thread":
            initializer = None  # ThreadPoolExecutor has no initializer param
        executor = executor_cls(max_workers=jobs, initializer=initializer, initargs=initargs)
        if return_exceptions:
            lazy = executor.map(_cu_call_safe, [(func, i) for i in items], chunksize=chunksize)
        else:
            lazy = executor.map(func, items, chunksize=chunksize)
        # the generator keeps the executor alive until iteration ends
        return self._lazy_executor_iter(executor, lazy)

    @staticmethod
    def _lazy_executor_iter(executor: Executor, lazy: Iterable[Any]) -> Iterator[Any]:
        try:
            yield from lazy
        finally:
            executor.shutdown(wait=True)

    # -- helpers ------------------------------------------------------------

    @staticmethod
    def _expand_filex(filex: Iterable[Any] | str) -> list:
        if isinstance(filex, str):
            if "\n" in filex:
                return filex.splitlines()  # newline-separated paths
            return sorted(_glob.glob(filex))
        return list(filex)

    @staticmethod
    def _as_tuple(item: Any) -> tuple:
        if not isinstance(item, (tuple, list)):
            raise CodeUtilsError(f"starmap-style methods need tuple items, got {type(item).__name__}: {item!r}")
        return tuple(item)


class _PoolAsyncResult:
    """Thin ``.get()`` wrapper so ``map_async``/``starmap_async`` can be
    returned directly from :meth:`RunParallel.run_Parallel`."""

    def __init__(self, async_result: Any, timeout: float | None) -> None:
        self._async_result = async_result
        self._timeout = timeout

    def get(self, timeout: float | None = None) -> Any:
        return self._async_result.get(timeout if timeout is not None else self._timeout)

    def wait(self, timeout: float | None = None) -> None:
        self._async_result.wait(timeout if timeout is not None else self._timeout)

    def ready(self) -> bool:
        return self._async_result.ready()

    def successful(self) -> bool:
        return self._async_result.successful()
