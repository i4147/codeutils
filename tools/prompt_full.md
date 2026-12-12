## Project Overview
Implement a comprehensive Python helper module named `codeutils` designed for advanced manipulation, analysis, and transformation of Python source code and files.

**Technical Constraints:**
- **Language:** Python 3.12+
- **Primary Engine:** Use `libcst` for all code transformations and parsing.
- **Dependencies:** `libcst`, `rich` (for terminal output).
- **Structure:** Single-file implementation. No CLI entry point or separate test suite required.
- **Documentation:** Include a comprehensive README and detailed docstrings for all classes/methods.

---

## 1. Core Architecture & Global Logic

### A. The `Transform` Framework
To ensure consistency across all modifiers, implement a `Transform` base class (or decorator) that standardizes the following pipeline:
1. **Resolution:** Handle both raw code (`str`) and file paths.
2. **Validation:** Run the input through the `Validator` class before processing.
3. **Execution:** Apply the transformation.
4. **Atomic Write:** Use the `AtomicWriter` to save changes.
5. **Post-Processing:** Handle backups, diffs, and result validation.
6. **Unified Output:** If the input was a string, return the modified string. If the input was a file, return the final content of that file as a string.

### B. Universal Parameters
Every transformer must support the following arguments:
- `dry_run`: Preview changes without writing.
- `silent`/`quiet`: Suppress console output.
- `backup`: Create a `.bak` file of the original.
- `diff`: Print a colorized before/after comparison using `colorify_diff`.
- `encoding` & `newline`: Standard file handling options.
- `on_error`: Options are `"raise"` or `"skip"`.

### C. Support Components
- **`Result` Dataclass:** When `summary=True`, return a `Result` object containing: `{source, changed: bool, delta_bytes: int, warnings: list, output: str}`. Otherwise, return a bare `str`.
- **`codeutils.configure()`:** A global configuration function to set terminal width, color toggles, default validation, and encoding.
- **`Validator` Class:** A utility to verify if input is valid Python code. Every `codeutils` operation must pass validation.
- **`AtomicWriter` Class:** Ensures files are written atomically while preserving original file modes. **Crucial:** Must include a fallback to standard `open().write()` for environments where `tempfile` fails (e.g., Termux SDCard).

---

## 2. Feature Modules

### LibCstStripper (Code Cleaning)
A class to strip elements from code. If a docstring is the only node in a function/class body, replace it with `pass`.
- **Toggles:** `strip_inline_comments`, `strip_comments`, `strip_docstrings`.
- **Preservation:** `preserve_shebang`, `preserve_lang_directives` (`# type`, `# fmt`, `# editor`, `# ruff`), `preserve_module_docstring`, `preserve_commented_out_code`.
- **Special Logic:**
    - `preserve_todos`: Keep `# TODO/FIXME/XXX` even if `strip_comments` is True.
    - `preserve_magic`: Keep `# noqa`, `# fmt: off/on`, `# pyright`, etc.
- **Formatting:** `collapse_whitespace` (trailing space/blank line normalization) and `ensure_final_newline`.

### ImportHelper (Import Management)
- **`lazify`:** Move top-level imports into the functions/classes that use them.
    - `only_3rd_party` / `only_stdlib` modes.
    - **Stdlib Exceptions:** Never move `os`, `sys`, `pathlib`, or `typing` imports used in function signatures (e.g., `Callable`, `Any`).
    - `exclude`: List of modules to never move.
    - `scope`: Define if it applies to `"function"`, `"class"`, or both.
    - `depth`: Level of recursion for nested definitions.
- **`unlazify`:** Reverse the lazify process.
- **`sorter`:** Sort imports based on `known_first_party`, `known_third_party`, `line_length`, and `sort_within_group`.
- **Utilities:** Include a `joiner+deduper` and an `unused_imports_remover`.

### CodeFormatter & Sorter
- **`custom_formatter`:** Use `libcst` to force elements of iterables (dicts, lists, sets), function references, and `print`/`raise` calls into a single line.
    - `max_line_length`: Only collapse if the result does not exceed this limit.
    - `collapse`: Set of targets (`"collections"`, `"calls"`, `"params"`, `"comprehensions"`).
- **`code_sorter`:** Organize file structure in order: Imports $\rightarrow$ Constants $\rightarrow$ Classes $\rightarrow$ Functions.
    - Support alphabetical sorting and `keep_dunder_order`.

### Annotator & Type Normalizer
- **`annotate`:** Add type hints based on `rounds` (passes).
    - `targets`: Choose between `"variables"`, `"functions"`, `"classes"`.
    - `use_typing`: Toggle between `Optional`/`List` vs PEP 585/604 (`|` operator).
    - `strict`: Raise error if a target cannot be fully annotated.
- **`unnotate`:** Strip type annotations while optionally keeping returns, params, or type comments.
- **`TypeHintNormalizer`:** Modernize annotations (e.g., `List` $\rightarrow$ `list`) and auto-inject `from __future__ import annotations`.

### ArgHelper
- **`add_short_flags`:** Automatically add short flags for `typer`, `argparse`, or `click`.
    - `conflict_strategy`: `"skip"` or `"number"` (e.g., `-v` becomes `-2`).
    - `respect_existing`: Do not overwrite existing flags.
    - **Note:** Preserve standard flags like `-h`.

### Analysis & Security Helpers (Read-Only)
- **`WhitespaceNormalizer`:** Normalize line endings, collapse 3+ blank lines to 2, and strip trailing whitespace.
- **`FindHelper/GrepHelper`:** List TODOs, all imports, the public API, and symbol usages.
- **`StatsHelper`:** Calculate LOC, comment ratio, counts of functions/classes, and cyclomatic complexity via `libcst`.
- **`SecurityHelper`:** Flag risky patterns: `eval`, `exec`, `subprocess(shell=True)`, unsafe `yaml.load`, `md5` for secrets, and bare `except:`.
- **`ComplexityHelper`:** Report McCabe complexity and identify "too complex" functions.

### Refactoring & Injection
- **`HeaderInjector`:** Manage license/copyright headers and shebangs.
- **`RenameHelper`:** Project-wide symbol renaming (updating definitions and references).
- **`RefactorHelper`:** Convert `print` $\rightarrow$ `logging`, inject `@deprecated` decorators, and convert old string formatting to f-strings.

---

## 3. Execution & Output

### ParallelRunner
Implement a `run_Parallel` method to execute functions across multiple files.
- **Configuration:** `glob` patterns, `recursive` search, `exclude` lists, and `jobs` count.
- **Methods:** Support `multiprocessing.pool` (map, starmap, etc.) and `concurrent.futures` (Process, Thread, and Interpreter pools for Python 3.14+).
- **Return:** Option to return a map of `{path: delta}`.
- **Safety:** Each batch must take a `SnapshotManager` snapshot (see Section 4) before any file is modified.

### UI/UX (Using `rich`)
For any function modifying code, the console output must follow this format:
`[current/total]    filename    delta_bytes`

**Requirements:**
- Adjust columns based on terminal width.
- Show only the filename, not the full path.
- **Color Coding for `delta_bytes`:**
    - **Green:** File size increased.
    - **Yellow:** File size reduced.
    - **Dim:** No change (0).
- **Final Summary:** Report the total space freed or occupied across the entire run.

---

## 4. Safety Net (Rollback & Recovery)

### SnapshotManager
Instead of relying only on `.bak` files, implement a simple snapshot system that saves the state of a directory before a `ParallelRunner` batch operation.
- Store snapshots in a dedicated folder (for example, `.codeutils_snapshots/<timestamp>/`) that preserves relative paths and file modes.
- Provide `create()`, `restore(snapshot_id)`, `list()`, and `prune(keep=N)` methods.
- Respect the same `include`/`exclude` patterns as `ParallelRunner`.
- Use `AtomicWriter` when restoring files.

### transactional_apply
A wrapper that applies a series of transforms to a set of files. If one transform fails or fails validation, it rolls back all changed files in that batch to their original state.
- Accept an ordered list of transforms and a list of target paths.
- Run all transforms in memory first where possible, and only write to disk once every transform has validated.
- On any failure, restore affected files from the `SnapshotManager` snapshot and return a `Result` with the failure reason and the files that were rolled back.
- Honor `dry_run` by reporting what would have been rolled back without touching disk.

---

## 5. Advanced Refactoring (Clean Code Suite)

### GuardClauseConverter
A function that converts deeply nested `if` statements into guard clauses (early returns), reducing indentation levels.
- Only convert patterns where the `else` branch is the sole remaining body and inverting the condition is safe.
- Skip cases with side effects in the `if` condition or where `try/finally` or `with` blocks would change behavior.
- Support a `max_depth` threshold so only sufficiently nested code is transformed.

### DocstringGenerator
A helper that analyzes function signatures and `Annotator` data to generate Google-style or NumPy-style docstring templates.
- Support a `style` parameter: `"google"` or `"numpy"`.
- Include `Args`/`Parameters`, `Returns`/`Returns`, and `Raises` sections where they can be inferred from the code.
- Use `TODO` placeholders for descriptions that cannot be inferred. Never invent behavioral claims.
- Leave existing docstrings untouched unless `overwrite=True` is set.

### ConstantExtractor
Find repeated hardcoded strings or magic numbers used across a file and move them to a `CONSTANTS` section at the top of the module.
- Configurable thresholds: `min_occurrences`, `min_length` (for strings), and an `ignore` set (e.g., `0`, `1`, `""`, `-1`).
- Ignore strings in docstrings, f-string literals, and `__all__`.
- Generate names in `UPPER_SNAKE_CASE` and avoid collisions with existing names.

---

## 6. Dependency & API Analysis

### DependencyGrapher
A function that analyzes imports to create a JSON map of which modules depend on which, helping identify circular imports.
- Output a JSON-serializable dict: `{module: [dependencies]}`.
- Include a `cycles` key listing detected circular import chains.
- Distinguish between top-level imports and imports inside functions, since the latter usually do not create import-time cycles.

### PublicAPIVerifier
A tool that checks whether all functions/classes intended to be public (no leading underscore) have docstrings and type hints.
- Respect `__all__` when it is present.
- Report results as a list of findings: `{path, symbol, missing: ["docstring", "return", "param:name"]}`.
- Support `strict` mode, which returns a non-zero status when findings exist.

### DeadCodeDetector
Identify functions or classes that are defined but never called or referenced within the project.
- Exclude entry points, `__all__` members, dunder methods, decorated functions (configurable), and names referenced via `getattr` strings where detectable.
- Report confidence levels, since dynamic references can produce false positives.

---

## 7. Python Version Migrator

### VersionAdapter
- Convert `asyncio.wait` (deprecated) to `asyncio.gather` or `asyncio.TaskGroup`, depending on the `target-version`.
- Convert `typing.Dict`, `typing.List`, `typing.Tuple`, and similar aliases to built-in generics (`dict`, `list`, `tuple`) when the target version is 3.9+.
- Convert `kwargs.get('key', default)` patterns to `match`/`case` only where the pattern is clearly a dispatch on a value. Skip all other cases, and report skipped candidates as warnings.

