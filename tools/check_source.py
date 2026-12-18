import ast
import io
import sys
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    paths = sorted((ROOT / "src").rglob("*.py")) + sorted((ROOT / "tests").rglob("*.py"))
    paths += [path for path in (ROOT / "tools").glob("*.py") if path.name != "validate_data.py"]
    paths += sorted((ROOT / "evaluation").rglob("*.py"))
    paths += sorted((ROOT / "benchmarks").rglob("*.py"))
    errors = []
    misplaced = {".py", ".sql", ".jsonl", ".log", ".zip", ".tmp", ".bak"}
    for path in ROOT.iterdir():
        if path.is_file() and path.suffix in misplaced:
            errors.append(f"{path.name}: move source/data/results into their owning directory")
    modules: dict[str, set[str]] = {}
    for path in paths:
        source = path.read_text(encoding="utf-8")
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.COMMENT and not token.string.startswith(
                ("#!", "# SPDX-", "# Copyright")
            ):
                errors.append(
                    f"{path.relative_to(ROOT)}:{token.start[0]}: remove handwritten comment"
                )
        tree = ast.parse(source, filename=str(path))
        relative = path.relative_to(ROOT)
        if relative.parts[0] != "src":
            continue
        module = ".".join(relative.with_suffix("").parts[1:])
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module)
            elif isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            if isinstance(node, ast.Name) and node.id in {"Any", "cast"}:
                errors.append(
                    f"{relative}:{node.lineno}: validate the boundary instead of a type escape"
                )
        modules[module] = imports
    finished: set[str] = set()
    active: set[str] = set()

    def visit(module: str) -> None:
        if module in active:
            errors.append(f"Import cycle includes {module}")
            return
        if module in finished:
            return
        active.add(module)
        for dependency in modules[module] & modules.keys():
            visit(dependency)
        active.remove(module)
        finished.add(module)

    for module in modules:
        visit(module)
    for error in errors:
        print(error, file=sys.stderr)
    if not errors:
        print(
            f"Source policy passed: {len(paths)} Python files; "
            "no comments, type escapes or import cycles"
        )
    return bool(errors)


if __name__ == "__main__":
    raise SystemExit(main())
