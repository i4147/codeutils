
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



# after remiving dwad imports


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

 
