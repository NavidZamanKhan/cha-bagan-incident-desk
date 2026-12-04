"""Verify backend/contracts/ imports only Python stdlib and backend.contracts.*."""

import ast
import pathlib
import sys


def test_contracts_only_import_stdlib_and_contracts() -> None:
    contracts_dir = pathlib.Path(__file__).resolve().parents[2] / "backend" / "contracts"
    py_files = sorted(contracts_dir.glob("*.py"))
    assert py_files, "Expected Python modules in backend/contracts/"

    allowed_top_level = set(sys.stdlib_module_names) | {"backend"}

    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in allowed_top_level, (
                        f"{path.name} imports forbidden external module {alias.name!r}"
                    )
                    if top == "backend":
                        assert alias.name.startswith("backend.contracts"), (
                            f"{path.name} imports non-contract backend module {alias.name!r}"
                        )
            elif isinstance(node, ast.ImportFrom):
                if node.module is None:
                    continue
                top = node.module.split(".")[0]
                assert top in allowed_top_level, (
                    f"{path.name} imports forbidden external module {node.module!r}"
                )
                if top == "backend":
                    assert node.module.startswith("backend.contracts"), (
                        f"{path.name} imports non-contract backend module {node.module!r}"
                    )
