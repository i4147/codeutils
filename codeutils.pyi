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
from libcst import RemovalSentinel

__all__ = ([
    "CodeUtilsError",
    "ParseError",
    "LibCstStripper",
    "ImportHelper",
    "CodeFormatter",
    "Annotator",
    "ArgHelper",
    "RunParallel",
    "RemovalSentinel",
])


class CodeUtilsError(Exception):
    ...


class ParseError(CodeUtilsError):
    ...


class LibCstStripper:
    preserve_commented_out_code: bool
    preserve_lang_directives: bool
    preserve_module_docstring: bool
    preserve_shebangs: bool
    strip_comments: bool
    strip_docstrings: bool
    strip_inline_comments: bool

    def __init__(self, *, strip_inline_comments: bool = True, strip_comments: bool = True, strip_docstrings: bool = True, preserve_shebangs: bool = True, preserve_lang_directives: bool = True, preserve_module_docstring: bool = False, preserve_commented_out_code: bool = False) -> None: ...

    def strip(self, code_or_file: str | os.PathLike | Any, *, inplace: bool = True) -> bool: ...

    def strip_code(self, code: str) -> str: ...

    def strip_file(self, path: str | os.PathLike, *, inplace: bool = True) -> bool: ...


class ImportHelper:
    def lazify(self, code_or_file: str | os.PathLike | Any, *, inplace: bool = False) -> str: ...

    def unlazify(self, code_or_file: str | os.PathLike | Any, *, inplace: bool = False) -> str: ...

    def sorter(self, code_or_file: str | os.PathLike | Any, *, sort_names: bool = False, inplace: bool = False) -> str: ...

    def joiner_deduper(self, code_or_file: str | os.PathLike | Any, *, inplace: bool = False) -> str: ...

    def unused_imports_remover(self, code_or_file: str | os.PathLike | Any, *, keep: Iterable[str] = (), respect_dunder_all: bool = True, inplace: bool = False) -> str: ...


class CodeFormatter:
    def custom_formatter(self, code_or_file: str | os.PathLike | Any, *, collapse_literals: bool = True, one_line_defs: bool = True, inplace: bool = False) -> str: ...

    def code_sorter(self, code_or_file: str | os.PathLike | Any, *, inplace: bool = False) -> str: ...


class Annotator:
    def annotate(self, code_or_file: str | os.PathLike | Any, *, passes: int = 6, fresh: bool = False, annotate_params: bool = True, annotate_returns: bool = True, inplace: bool = False) -> str: ...

    def unnotate(self, code_or_file: str | os.PathLike | Any, *, inplace: bool = False) -> str: ...


class ArgHelper:
    def add_short_flags(self, code_or_file: str | os.PathLike | Any, *, frameworks: str = "auto", inplace: bool = False) -> str: ...

    def colorify_diff(self, diff_or_old: str, new: str | None = None, *, colorize: bool | None = None, fromfile: str = "a", tofile: str = "b") -> str: ...

    def add_cache_support(self, code_or_file: str | os.PathLike | Any, *, functions: Iterable[str] | str | None = None, maxsize: int | None = None, inplace: bool = False) -> str: ...

    def add_undo_support(self, code_or_file: str | os.PathLike | Any, *, functions: Iterable[str] | str | None = None, watch_params: Sequence[str] = ..., inplace: bool = False) -> str: ...

    def add_backup_support(self, code_or_file: str | os.PathLike | Any, *, functions: Iterable[str] | str | None = None, suffix: str = ".bak", inplace: bool = False) -> str: ...


class RunParallel:
    jobs: int
    method: str

    def __init__(self, *, jobs: int = 4, method: str = "imap") -> None: ...

    @classmethod
    def methods(cls) -> list[str]: ...

    def run_Parallel(self, func: Callable, filex: Iterable[Any] | str, method: str | None = None, jobs: int | None = None, *, chunksize: int | None = None, as_iterator: bool = False, return_exceptions: bool = False, initializer: Callable | None = None, initargs: tuple = (), timeout: float | None = None) -> Any: ...
