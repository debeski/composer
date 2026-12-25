"""The shape of the code: which way imports go, and that a package is entered through its front door.

`docs/code-map.md` says what the rules are for. The imports inside functions are
deliberate (they break cycles between packages, and tests replace names through
them), so only inside one package do they count as imports.
"""

import ast
import importlib
import inspect
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "composer"


def _module_name(path):
    parts = path.relative_to(ROOT).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _packages(folder):
    """The modules that are folders: `checkup` and the like."""
    return {path.parent.name for path in folder.glob("*/__init__.py")}


def _doubled(folder):
    """Packages with a module of the same name beside them. Python loads the package and never the file."""
    return sorted(name for name in _packages(folder) if (folder / f"{name}.py").exists())


# A package comes after a file of the same name, as it does for Python.
MODULES = {_module_name(path): path for path in sorted(PACKAGE.rglob("*.py"), key=lambda path: path.name == "__init__.py")}
PACKAGES = {f"composer.{name}" for name in _packages(PACKAGE)}


def _imports(name):
    """``(line, module it names, {name it takes: name it gets here}, inside a function)`` for each import of Composer's own code."""
    path = MODULES[name]
    found = []

    def walk(node, inside):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ImportFrom):
                base = name.split(".") if path.name == "__init__.py" else name.split(".")[:-1]
                base = base[:len(base) - (child.level - 1)] if child.level else []
                target = ".".join([*base, *([child.module] if child.module else [])])
                if target.split(".")[0] == "composer":
                    found.append((child.lineno, target, {alias.name: alias.asname or alias.name for alias in child.names}, inside))
            elif isinstance(child, ast.Import):
                found.extend(
                    (child.lineno, alias.name, {}, inside) for alias in child.names if alias.name.split(".")[0] == "composer")
            walk(child, inside or isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)))

    walk(ast.parse(path.read_text(encoding="utf-8")), False)
    return found


def _targets(name, lazy):
    """The Composer modules ``name`` imports; ``lazy`` counts the imports inside functions too."""
    targets = set()
    for _line, module, names, inside in _imports(name):
        if inside and not lazy:
            continue
        submodules = {f"{module}.{taken}" for taken in names if f"{module}.{taken}" in MODULES}
        # `from . import x` takes the submodule x; anything else needs the package's own code.
        targets |= submodules
        if set(names) - {target.rsplit(".", 1)[1] for target in submodules} or not names:
            targets.add(module)
    return targets - {name}


def _cycle(graph):
    """One cycle of ``graph`` as a list of names, or []."""
    done, path = set(), []

    def visit(node):
        if node in path:
            return [*path[path.index(node):], node]
        if node in done:
            return []
        path.append(node)
        for target in sorted(graph.get(node, ())):
            found = visit(target)
            if found:
                return found
        path.pop()
        done.add(node)
        return []

    for start in sorted(graph):
        found = visit(start)
        if found:
            return found
    return []


class ImportDirectionTests(unittest.TestCase):
    def test_no_module_needs_itself_to_load(self):
        self.assertEqual(_cycle({name: _targets(name, lazy=False) for name in MODULES}), [])

    def test_inside_a_package_imports_go_one_way(self):
        for package in sorted(PACKAGES):
            members = {name for name in MODULES if name.startswith(f"{package}.")}
            with self.subTest(package=package):
                graph = {name: _targets(name, lazy=True) for name in members}
                self.assertEqual(_cycle({name: targets & members for name, targets in graph.items()}), [])
                for name, targets in graph.items():
                    self.assertNotIn(package, targets, f"{name} imports its own package: name the module instead")

    def test_a_package_is_imported_from_outside_as_a_whole(self):
        wrong = [
            f"{MODULES[name].relative_to(ROOT)}:{line} imports {module}"
            for name in MODULES
            for line, module, names, _inside in _imports(name)
            for package in PACKAGES
            if not name.startswith(package) and (
                module.startswith(f"{package}.") or (module == package and any(f"{package}.{taken}" in MODULES for taken in names))
            )
        ]
        self.assertEqual(wrong, [])

    def test_every_import_resolves(self):
        """One inside a function would fail only when that branch runs, on somebody's server."""
        for name in MODULES:
            for line, module, names, _inside in _imports(name):
                with self.subTest(where=f"{name}:{line}"):
                    self.assertIn(module, MODULES)
                    loaded = importlib.import_module(module)
                    for taken in names:
                        self.assertTrue(
                            hasattr(loaded, taken) or f"{module}.{taken}" in MODULES, f"{module} has no {taken}")

    def test_every_name_read_from_a_composer_module_is_there(self):
        """`module.name` where ``module`` is one of Composer's own: a package must offer what others read from it."""
        for name in MODULES:
            tree = ast.parse(MODULES[name].read_text(encoding="utf-8"))
            bound = {}
            for _line, module, names, _inside in _imports(name):
                bound.update({here: f"{module}.{taken}" for taken, here in names.items() if f"{module}.{taken}" in MODULES})
            assigned = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)):
                    continue
                module = bound.get(node.value.id)
                if module is None or node.value.id in assigned:
                    continue
                with self.subTest(where=f"{name}:{node.lineno}"):
                    self.assertTrue(hasattr(importlib.import_module(module), node.attr), f"{module} has no {node.attr}")
                    self.assertFalse(
                        f"{module}.{node.attr}" in MODULES and module in PACKAGES and not name.startswith(f"{module}."),
                        f"{module}.{node.attr} is inside the package: import what you need from {module}",
                    )


class PackageTests(unittest.TestCase):
    def test_no_old_module_beside_its_package(self):
        """A merge from before the split can bring `composer/x.py` back beside `composer/x/`; Python would ignore it."""
        self.assertEqual(_doubled(PACKAGE), [])

    def test_an_old_module_beside_its_package_is_noticed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "checkup").mkdir()
            (root / "checkup" / "__init__.py").touch()
            (root / "config.py").touch()
            self.assertEqual(_doubled(root), [])
            (root / "checkup.py").touch()
            self.assertEqual(_doubled(root), ["checkup"])

    def test_every_module_says_what_it_is_for(self):
        silent = [
            name for name, path in MODULES.items()
            if name not in ("composer", "composer.__main__")
            and not ast.get_docstring(ast.parse(path.read_text(encoding="utf-8")))
        ]
        self.assertEqual(silent, [])

    def test_the_map_names_every_module(self):
        text = (ROOT / "docs" / "code-map.md").read_text(encoding="utf-8")
        top = {name.split(".")[1] for name in MODULES if "." in name} - {"__main__"}
        self.assertEqual(sorted(name for name in top if f"`{name}`" not in text and f"`{name}/`" not in text), [])

    def test_a_class_made_of_pieces_defines_nothing_twice(self):
        """Two pieces with the same method would hide one of them without a word."""
        from composer.agent import ComposerAgent
        from composer.launcher import DockerComposeLauncher
        from composer.watcher import WatchRuntime

        for whole in (DockerComposeLauncher, ComposerAgent, WatchRuntime):
            homes, names = {}, {}
            for piece in inspect.getmro(whole):
                if not piece.__module__.startswith("composer."):
                    continue
                names.setdefault(piece.__name__, []).append(piece.__module__)
                for member in vars(piece):
                    if not (member.startswith("__") and member.endswith("__")):
                        homes.setdefault(member, []).append(f"{piece.__module__}.{piece.__name__}")
            with self.subTest(whole=whole.__name__):
                self.assertEqual({member: where for member, where in homes.items() if len(where) > 1}, {})
                self.assertEqual({name: where for name, where in names.items() if len(where) > 1}, {})

    def test_the_operations_preview_finds_every_repair_it_names(self):
        """It skips a name it cannot find, so one lost from the package would vanish from the card."""
        from composer import agent_installer, ops

        for entry in ops.deployment_check._PREVIEWABLE:
            self.assertTrue(callable(getattr(agent_installer, entry[1], None)), entry)


if __name__ == "__main__":
    unittest.main()
