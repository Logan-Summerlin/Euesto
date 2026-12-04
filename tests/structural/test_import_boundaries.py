import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_framework_neutral_and_executor_layers_do_not_import_application_layers() -> None:
    for package in ("shared", "executor"):
        for path in (ROOT / package).rglob("*.py"):
            imports = _imports(path)
            assert not any(name == "src" or name.startswith("src.") for name in imports), path
            if package == "shared":
                assert not any(
                    name == "server" or name.startswith("server.") for name in imports
                ), path


def test_the_desktop_does_not_import_the_gateway() -> None:
    for path in [ROOT / "app.py", *(ROOT / "src").rglob("*.py")]:
        imports = _imports(path)
        assert not any(name == "server" or name.startswith("server.") for name in imports), path


def test_egress_proxy_is_standalone_standard_library_code() -> None:
    internal = ("src", "server", "shared", "executor")
    for path in (ROOT / "egress").rglob("*.py"):
        imports = _imports(path)
        assert not any(
            name == package or name.startswith(package + ".")
            for name in imports
            for package in internal
        ), path


def test_runner_is_standalone_standard_library_code() -> None:
    """The runner image carries only ``runner/``, so it may import nothing else (plan 2.1)."""
    import sys

    for path in (ROOT / "runner").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:
                continue  # relative imports stay inside the runner package
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            else:
                continue
            for module in modules:
                top = module.split(".", 1)[0]
                assert top in sys.stdlib_module_names or top == "__future__", (path, module)
