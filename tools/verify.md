class CodeVerifier:
    """Check that Python source parses and compiles without executing it."""
    def verify(self, source: str, filename: str = "<string>") -> None:
        try:
            ast.parse(source, filename=filename)
            compile(source, filename, "exec")
        except (SyntaxError, ValueError, TypeError) as exc:
# for ImportHelper
def verify(old: bytes, new: bytes, filename: str) -> None:
    compile(new, filename, "exec", dont_inherit=True)
    a, b = ast.parse(old), ast.parse(new)
    def keys(tree: ast.AST):
        return Counter(k for n in ast.walk(tree) for k in ast_keys(n))
    before, after = keys(a), keys(b)
    if set(before) != set(after):
        raise ValueError(f"imports lost or invented: {set(before) ^ set(after)}")
    if ast.dump(_Skeleton().visit(a)) != ast.dump(_Skeleton().visit(b)):
        raise ValueError("non-import code changed")
# after remiving dead imports
    """Verify transformed code: parses, compiles, and same non-import code."""
    try:
        compile(new_source, "<transformed>", "exec")
        tree_new = ast.parse(new_source)
        ast.parse(original)
    except SyntaxError:
        return False
    # structural sanity: import statement count should not increase
    def count_imports(tree: ast.AST):
        return sum(1 for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)))
    if count_imports(ast.parse(original)) < count_imports(tree_new):
        return False
    return True
i want to add atomic_writer and a verifier like the ones above,
also add a remove_blank_lines to python stripper and make it default
suppose i wrote following script that uses codeutils module.
it wont be memory optim, and every function must use the output of prev function to make it optimized.
or we can make a pipeline for chained usage like my script bellow.
import argparse
import ast
import os
import stat
import sys
import tempfile
import tokenize
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from codeutils import (
    Annotator,
    ArgHelper,
    ImportHelper,
    LibCstStripper,
    RunParallel,
)
@dataclass(frozen=True)
class FileResult:
    path: str
    success: bool
    message: str
class CodeVerifier:
    def verify(self, source: str, filename: str = "<string>") -> None:
        try:
            ast.parse(source, filename=filename)
            compile(source, filename, "exec")
        except (SyntaxError, ValueError, TypeError) as exc:
            raise ValueError(f"{filename}: invalid or uncompilable Python: {exc}") from exc
def uses_cli_framework(source: str) -> bool:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    frameworks = {"argparse", "click", "typer"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name.split(".", 1)[0] in frameworks for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").split(".", 1)[0]
            if module in frameworks:
                return True
    return False
def transform_file(filename: str) -> FileResult:
    """Transform one file in memory, verify it, then replace it atomically."""
    path = Path(filename)
    try:
        # Respect Python source encoding declarations such as # -*- coding: ... -*-.
        with tokenize.open(path) as source_file:
            source = source_file.read()
            encoding = source_file.encoding
        verifier = CodeVerifier()
        verifier.verify(source, str(path))
        stripper = LibCstStripper(
            strip_inline_comments=True,
            strip_comments=True,
            strip_docstrings=True,
            preserve_shebangs=True,
            preserve_lang_directives=True,
            preserve_module_docstring=False,
            preserve_commented_out_code=True,
        )
        imports = ImportHelper()
        annotator = Annotator()
        arg_helper = ArgHelper()
        # Keep each transformation in memory so a failure does not leave a
        # partially transformed file on disk.
        transformed = stripper.strip_code(source)
        transformed = imports.lazify(transformed, inplace=False)
        transformed = imports.sorter(
            transformed,
            sort_names=True,
            inplace=False,
        )
        transformed = imports.joiner_deduper(transformed, inplace=False)
        transformed = imports.unused_imports_remover(
            transformed,
            respect_dunder_all=True,
            inplace=False,
        )
        transformed = annotator.annotate(
            transformed,
            passes=6,
            fresh=False,
            annotate_params=True,
            annotate_returns=True,
            inplace=False,
        )
        if uses_cli_framework(transformed):
            transformed = arg_helper.add_short_flags(
                transformed,
                frameworks="auto",
                inplace=False,
            )
        verifier.verify(transformed, str(path))
        # Write to a temporary file beside the original, then replace it.
        original_mode = stat.S_IMODE(path.stat().st_mode)
        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=path.parent,
        )
        try:
            with os.fdopen(
                fd,
                "w",
                encoding=encoding,
                newline="",
            ) as temporary_file:
                temporary_file.write(transformed)
            os.chmod(temporary_name, original_mode)
            os.replace(temporary_name, path)
        except Exception:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass
            raise
        return FileResult(str(path), True, "transformed and verified")
    except Exception as exc:
        return FileResult(str(path), False, str(exc))
def collect_python_files(inputs: Iterable[str]) -> list[str]:
    """Expand file and directory inputs into a sorted, deduplicated .py list."""
    files: set[Path] = set()
    for item in inputs:
        path = Path(item)
        if not path.exists():
            raise FileNotFoundError(f"Input does not exist: {path}")
        if path.is_file():
            if path.suffix.lower() != ".py":
                raise ValueError(f"Not a Python file: {path}")
            files.add(path)
        elif path.is_dir():
            files.update(candidate for candidate in path.rglob("*.py") if candidate.is_file())
        else:
            raise ValueError(f"Input is neither a regular file nor a directory: {path}")
    return [str(path) for path in sorted(files)]
def main() -> int:
    available_methods = RunParallel.methods()
    parser = argparse.ArgumentParser(description="Apply codeutils transformations to Python files in place.")
    parser.add_argument(
        "inputs",
        nargs="+",
        help="One or more Python files or directories to process recursively.",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=4,
        help="Number of parallel workers (default: 4).",
    )
    parser.add_argument(
        "--method",
        choices=available_methods,
        default="imap",
        help=f"Parallel processing method (default: imap; available: {', '.join(available_methods)}).",
    )
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    try:
        files = collect_python_files(args.inputs)
    except (FileNotFoundError, ValueError) as exc:
        parser.error(str(exc))
    if not files:
        print("No Python files found.", file=sys.stderr)
        return 1
    runner = RunParallel(jobs=args.jobs, method=args.method)
    results = runner.run_Parallel(
        transform_file,
        files,
        method=args.method,
        jobs=args.jobs,
        return_exceptions=False,
    )
    failures = 0
    for result in results:
        if isinstance(result, FileResult):
            status = "OK" if result.success else "ERROR"
            print(f"[{status}] {result.path}: {result.message}")
            failures += not result.success
        else:
            # Defensive handling if the parallel runner returns an unexpected
            # result shape.
            print(f"[ERROR] Unexpected worker result: {result!r}", file=sys.stderr)
            failures += 1
    return 1 if failures else 0
if __name__ == "__main__":
    raise SystemExit(main())
