# codeutils

A single-file helper module for working with Python code and files, built
entirely on [LibCST](https://libcst.readthedocs.io) — Facebook's lossless
concrete-syntax-tree parser. Because LibCST preserves every byte of
formatting, each transformation only touches exactly what it was asked to
touch and leaves the rest of your file alone.

- **One file** (`codeutils.py`, ~3100 lines), zero configuration, easy to

  vendor into any project.

- **Python 3.12+**, single dependency: `libcst >= 1.0`.
- **No joblib** — `RunParallel` deliberately ships with standard-library

  backends only.

```bash
pip install libcst          # the only dependency
cp codeutils.py your_project/
```

## Conventions (apply to every class)

Every transforming method takes `code_or_file` as its first argument:

- a string containing Python **source**,
- a **path** (`str` / `pathlib.Path` / `os.PathLike`),
- or a file-like object with `.read()`.

A string is treated as a *path* only when it is a single line that looks
like one (ends in `.py`, starts with `/`, `./`, `../`, `~`, or contains a
path separator) — and you get a clear `CodeUtilsError` if such a file does
not exist. Everything else is treated as source code.

Transforming methods **return the new source** as a string. Files are only
ever written when you pass `inplace=True` (and the input was a file).
Errors surface as `CodeUtilsError` subclasses.

---

## LibCstStripper — remove comments & docstrings

```python
from codeutils import LibCstStripper

stripper = LibCstStripper(
    strip_inline_comments=True,      # x = 1  # noqa
    strip_comments=True,             # standalone comment lines
    strip_docstrings=True,           # module/class/function docstrings
    preserve_shebangs=True,          # #!/usr/bin/env python3
    preserve_lang_directives=True,   # # type:, # noqa, # fmt: off, # pylint: ...
    preserve_module_docstring=False,
    preserve_commented_out_code=False,  # keep "# x = 5" style blocks
)

stripper.strip("app.py", inplace=True)   # rewrite file, -> True if changed
stripper.strip_code(source)              # string in, string out
```

Directive detection covers mypy (`# type: int`, `# type: ignore`), flake8
(`# noqa`, `# noqa: E501`), black (`# fmt: off/on`), pylint, isort, ruff,
pyright, pyre, coverage, pragma, bandit and friends. Commented-out code is
detected by parsing consecutive comment lines as Python — a commented
`# import os` or a commented-out function survives when
`preserve_commented_out_code=True`. A function left with an empty body
after docstring removal gets a `pass`. `strip()` returns a bool: `True`
when something actually changed (idempotent — a second run returns
`False`).

## ImportHelper — lazy imports, sorting, dedup, unused removal

Usage analysis is scope-metadata based, so it follows Python's real name
resolution: attribute chains (`os.path.join`) count as uses of `import
os.path`, uses on decorators/parameter defaults/annotations of top-level
defs keep the import at module level, and a method gets its own import
because class-level imports are invisible to methods.

```python
from codeutils import ImportHelper
ih = ImportHelper()

ih.lazify("app.py", inplace=True)        # move imports into the functions that use them
ih.unlazify("app.py", inplace=True)      # ...and back (only unconditional imports)
ih.sorter("app.py", sort_names=True)     # sort each contiguous import run
ih.joiner_deduper("app.py")              # merge/dedupe from-imports and aliased imports
ih.unused_imports_remover("app.py")      # drop aliases nothing references
```

Guards: `import *` and `from __future__` are never moved or removed; names
listed in `__all__` are kept (`respect_dunder_all=False` to override, or
pass `keep=[...]`); lazify refuses to move a name that is also used at
module level (constants, decorators, defaults); unlazify leaves imports
nested in `if`/`try` blocks where they are.

## CodeFormatter — compact formatting & statement ordering

```python
from codeutils import CodeFormatter
cf = CodeFormatter()

cf.custom_formatter(src)   # collapse multi-line dict/list/set/tuple/call literals
                           # to one line; short defs become one-liners:
                           #   def f():
                           #       return 1      ->   def f(): return 1
                           # multi-line signatures are joined too
cf.code_sorter(src)        # docstring -> __future__ -> imports -> constants
                           # -> classes -> functions -> the rest (in order)
```

Collections containing comments inside their brackets are *not* collapsed
(that would delete the comment); one-element tuples keep their comma.
`code_sorter` only reorders top-level statements — intended for
declarative-style modules, since reordering can change behaviour when
statements depend on each other.

## Annotator — heuristic type annotations

```python
from codeutils import Annotator
ann = Annotator()

ann.annotate("app.py", inplace=True, passes=6, fresh=False)
ann.unnotate("app.py", inplace=True)   # strip all annotations again
```

`annotate` runs up to `passes` (default 6) inference rounds; each round
re-parses the previous round's output, so annotations added early
propagate through later statements (`a = 1` → `b = a` → `c = b + 2` all
become `int` over the rounds). With `fresh=True` existing annotations are
stripped first.

What it infers: literals, collection literals (`list[int]`,
`dict[str, int]`), builtin constructors, a table of common builtins and
str/list/dict/set methods, expression propagation through annotated
variables, function return types (all `return`s must agree; generators are
skipped) and parameter types from module-level call sites passing
literals. It is **pragmatic, not a type checker**: anything ambiguous is
left alone, and `global`/`nonlocal` names are never annotated (that would
be a `SyntaxError`). Run mypy/pyright afterwards as usual.

`unnotate` converts `AnnAssign` back to plain assignments, removes bare
declarations (`x: int` with no value) and clears parameter/return
annotations; `type` aliases and `TypeVar`s are left alone.

## ArgHelper — CLI-source surgery & coloured diffs

```python
from codeutils import ArgHelper
ah = ArgHelper()

ah.add_short_flags("cli.py", inplace=True)     # argparse + click + typer, auto-detected
ah.add_short_flags(src, frameworks="typer")   # restrict to one framework
ah.colorify_diff(old, new)                    # unified diff with ANSI colours
ah.colorify_diff(diff_text)                   # colour an existing diff string
```

`add_short_flags` gives every long-only flag its first free short letter
(`--verbose` → `-v`, or `-e` when `-v` is taken); `-h` is reserved,
existing shorts are never touched, letters are deduplicated module-wide,
and typer shorts are inserted *after* a positional default value so
`typer.Option("d", "-n", "--name")` stays valid.

`colorify_diff` is built for a `--diff` flag: file headers bold cyan, `@@`
hunks magenta, removals red, additions green; pass `colorize=False` for
plain output or leave the default to auto-detect a TTY.

### cache / undo / backup injection

```python
ah.add_cache_support(src, functions=["load"], maxsize=128)
ah.add_undo_support(src, functions="all")                      # or marker comments
ah.add_backup_support(src, functions=["write_report"], suffix=".bak")
```

Each injects a small self-contained helper block after the import block
and decorates the selected functions (injection is idempotent — running
it twice does not duplicate anything). Which functions:

- `functions=None` — functions carrying a marker comment above the `def`:

  `# codeutils: cache`, `# codeutils: undo`, `# codeutils: backup`;

- `functions=["name", ...]` — explicit names;
- `functions="all"` — every top-level function.

`add_cache_support` injects `from functools import lru_cache as
_codeutils_cache` and applies `@_codeutils_cache` (or
`@_codeutils_cache(maxsize=N)`). `add_undo_support` injects an undo stack
plus `_codeutils_undo(n=1)` and `@_codeutils_undoable`, which snapshots
the files passed in *watch parameters* (by default parameters named
path/file/filename/filepath/dst/out/output/target/dest — configure with
`watch_params=`), restores them automatically on exception, and pushes a
rollback onto the stack on success. `add_backup_support` injects
`_codeutils_backup(path)` plus `@_codeutils_backup_writes`, which copies
each watched file to `<name><suffix>` before every call.

## RunParallel — many backends, one call

```python
from codeutils import RunParallel
rp = RunParallel()

# filex is a glob, any iterable, or newline-separated paths
results = rp.run_Parallel(process, "data/*.json", method="imap", jobs=8)

# starmap-style methods unpack tuple items:
rp.run_Parallel(work, [(a, b) for a, b in pairs], method="starmap", jobs=4)
```

Methods:

| family | methods |
| --- | --- |
| `multiprocessing.Pool` | `apply_async`, `map`, `starmap`, `imap`, `imap_unordered`, `map_async`, `starmap_async` |
| `concurrent.futures` | `cf.process` (ProcessPoolExecutor), `cf.thread` (ThreadPoolExecutor), `cf.interpreter` (InterpreterPoolExecutor, Python 3.14+) |

Useful keyword arguments: `chunksize`, `as_iterator=True` (keep the lazy
iterator of `imap`/executor-map; the pool stays alive until it is
exhausted), `return_exceptions=True` (get exception objects per item
instead of raising — not available for the starmap variants),
`initializer`/`initargs`, `timeout` (for the `*.get()` waits).
`run_Parallel` also accepts aliases like `process_pool`/`threadpool`.

`func` must be picklable (define it at module top level, not a lambda or
closure) for the process-based backends; `cf.interpreter` raises a clear
`CodeUtilsError` on interpreters older than 3.14. joblib is intentionally
not supported.

---

## Error handling

Everything raised derives from `CodeUtilsError`; unparsable source raises
`ParseError`. Missing files that *look* like paths, unknown method names
and non-tuple items for starmap all raise `CodeUtilsError` with a message
that says what to do instead.

## Testing

The module was verified with four test scripts (smoke tests per class, a
robustness run over gnarly syntax — match statements, walrus, async,
starred literals, nested functions — and a full self-transformation of
`codeutils.py` by every method, including a chained run of all of them in
sequence). `strip` is idempotent; lazify→unlazify round-trips.
