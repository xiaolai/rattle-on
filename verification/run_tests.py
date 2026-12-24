"""Run each test environment separately and detect silent discovery losses."""
import ast
import inspect
from pathlib import Path
import sys
import unittest

REQUIRED = {
    "server": "auth candidate docker go_module identifiers install project_evidence project_runner replay service smoke_worker spool upstream verification",
    "mcp": "bridge http pools",
}


class CoverageResult(unittest.TextTestResult):
    """Count only tests that actually complete successfully."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.passed = set()

    def addSuccess(self, test):
        # PoolCases is a mixin. Count the defining file of each method.
        method = getattr(test, test._testMethodName)
        source = inspect.unwrap(method)
        self.passed.add((Path(inspect.getfile(source)).resolve(), source.__qualname__, type(test)))
        super().addSuccess(test)


def run(folder, target):
    required = {folder / "tests" / f"test_{name}.py" for name in REQUIRED[target].split()}
    sys.path.insert(0, str(folder))
    suite = unittest.defaultTestLoader.discover(str(folder / "tests"))
    if unittest.defaultTestLoader.errors:
        raise ImportError("\n".join(unittest.defaultTestLoader.errors))
    result = unittest.TextTestRunner(resultclass=CoverageResult).run(suite)
    definitions = {(path, name) for path, name, _ in result.passed}
    missing = required - {path for path, _ in definitions}
    if missing:
        raise ValueError("No passing tests in required modules: " + ", ".join(sorted(p.name for p in missing)))
    modules = {Path(m.__file__).resolve(): m for m in list(sys.modules.values())
               if getattr(m, "__file__", None) and Path(m.__file__).name.startswith("test_")}
    for path in required:
        names = set()
        classes = set()
        for cls in ast.parse(path.read_bytes()).body:
            if isinstance(cls, (ast.FunctionDef, ast.AsyncFunctionDef)) and cls.name.startswith("test"):
                raise ValueError(f"Undiscovered module test: {path.name} {cls.name}")
            if not isinstance(cls, ast.ClassDef):
                continue
            if cls.name in classes:
                raise ValueError(f"Duplicate class: {path.name} {cls.name}")
            classes.add(cls.name)
            concrete = getattr(modules[path], cls.name, None)
            if inspect.isclass(concrete) and issubclass(concrete, unittest.TestCase):
                # Python selects the first implementation in the MRO.
                seen = set()
                for base in concrete.__mro__:
                    for key, method in vars(base).items():
                        if key.startswith("test") and key not in seen and inspect.isfunction(method):
                            seen.add(key)
                            source = inspect.unwrap(method)
                            identity = (Path(inspect.getfile(source)).resolve(), source.__qualname__, concrete)
                            if identity not in result.passed:
                                raise ValueError(f"Missing execution: {cls.name}.{key}")
            for method in cls.body:
                if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and method.name.startswith("test"):
                    name = f"{cls.name}.{method.name}"
                    if name in names:
                        raise ValueError(f"Duplicate test: {path.name} {name}")
                    names.add(name)
                    if (path, name) not in definitions:
                        raise ValueError(f"Required test did not pass: {path.name} {name}")
    return result.wasSuccessful()


if __name__ == "__main__":
    if not run(Path.cwd(), sys.argv[1]):
        sys.exit(1)
    Path(sys.argv[2]).write_text("completed")
