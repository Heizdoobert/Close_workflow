"""Guard statically named imports without importing the application.

Dynamic imports and module attributes created at runtime need behavior tests.
This guard deliberately leaves public definitions alone: an apparent unused export
may be part of the supported surface in docs/public-api.md.
"""

import ast
from pathlib import Path

try:
    import tomllib
except ImportError:  # Python 3.9
    import tomli as tomllib


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "flow_engine"
MODULES = {path.stem: path for path in PACKAGE.glob("*.py")}

# Explicit roots used by this package. Add a new stdlib root here only after
# checking its availability on the Python 3.10 floor and supported platforms.
STDLIB_ROOTS = {
    "__future__", "ast", "codecs", "collections", "concurrent", "contextlib", "contextvars",
    "csv", "ctypes", "dataclasses", "datetime", "email", "fcntl", "fnmatch",
    "functools", "hashlib", "http", "io", "json", "logging", "math", "msvcrt", "ntpath", "os",
    "pathlib", "random", "re", "secrets", "shlex", "shutil", "signal",
    "smtplib", "socket", "sqlite3", "subprocess", "sys", "tarfile",
    "tempfile", "threading", "time", "tomllib", "typing", "urllib", "uuid",
}


def _bound_names(tree):
    """Names bound by top-level statements, including deliberate re-exports."""
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                names.update(child.id for child in ast.walk(target) if isinstance(child, ast.Name))
    return names


def _internal_errors(trees):
    bound = {name: _bound_names(tree) for name, tree in trees.items()}
    missing = []
    for source, tree in trees.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("flow_engine."):
                        target = alias.name.split(".")[1]
                        if target not in trees or alias.name.count(".") != 1:
                            missing.append("{}:{} missing module {}".format(source, node.lineno, target))
            elif isinstance(node, ast.ImportFrom):
                if node.level > 1:
                    missing.append("{}:{} relative import escapes package".format(source, node.lineno))
                elif node.level == 1 and node.module is None:
                    for alias in node.names:
                        if alias.name not in trees and alias.name not in bound["__init__"]:
                            missing.append("{}:{} missing package export {}".format(source, node.lineno, alias.name))
                elif node.module == "flow_engine" or node.level == 1 and node.module == "":
                    for alias in node.names:
                        if alias.name not in trees and alias.name not in bound["__init__"]:
                            missing.append("{}:{} missing package export {}".format(source, node.lineno, alias.name))
                elif node.module and (node.level == 1 or node.module.startswith("flow_engine.")):
                    target = node.module.split(".")[1] if node.level == 0 else node.module.split(".")[0]
                    if target not in trees or "." in node.module.split(".", 1)[-1]:
                        missing.append("{}:{} missing module {}".format(source, node.lineno, target))
                    else:
                        for alias in node.names:
                            if alias.name != "*" and alias.name not in bound[target]:
                                missing.append("{}:{} missing export {}.{}".format(source, node.lineno, target, alias.name))
    return missing


def test_internal_import_targets_and_explicit_exports_exist():
    trees = {name: ast.parse(path.read_text(encoding="utf-8")) for name, path in MODULES.items()}
    missing = _internal_errors(trees)
    assert not missing, "\n".join(missing)


def _unknown_roots(trees):
    allowed = STDLIB_ROOTS | {"flow_engine", "tomli"}
    unknown = []
    for source, tree in trees.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                roots = [node.module.split(".")[0]]
            else:
                continue
            unknown.extend("{}:{} {}".format(source, node.lineno, root) for root in roots if root not in allowed)
    return unknown


def test_external_import_roots_are_declared_or_stdlib():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = project["project"]["dependencies"]
    assert any(item.startswith("tomli;") for item in dependencies)
    trees = {name: ast.parse(path.read_text(encoding="utf-8")) for name, path in MODULES.items()}
    unknown = _unknown_roots(trees)
    assert not unknown, "Unknown import roots (declare a dependency or verify stdlib):\n" + "\n".join(unknown)


def test_static_import_guard_rejects_missing_targets_and_exports():
    trees = {
        "__init__": ast.parse("__version__ = '0.5.0'"),
        "known": ast.parse("def present(): pass"),
        "consumer": ast.parse("from .unknown import item\nfrom .known import absent\nfrom flow_engine import unknown\n"),
    }
    errors = _internal_errors(trees)
    assert any("missing module unknown" in error for error in errors)
    assert any("missing export known.absent" in error for error in errors)
    assert any("missing package export unknown" in error for error in errors)


def test_static_import_guard_rejects_undeclared_root():
    unknown = _unknown_roots({"consumer": ast.parse("import third_party_library")})
    assert any("third_party_library" in error for error in unknown)
