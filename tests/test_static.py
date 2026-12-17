import ast
import builtins
from pathlib import Path
import unittest

SRC = Path(__file__).resolve().parents[1] / "src" / "binus_failsafe"


class StaticChecks(unittest.TestCase):
    def test_no_undefined_global_names(self):
        """Catches a dropped import on paths that no fixture executes."""
        problems = []
        for path in sorted(SRC.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            known = set(dir(builtins)) | {"__file__"}
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    known.add(node.name)
                elif isinstance(node, ast.arg):
                    known.add(node.arg)
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    known.update((a.asname or a.name).split(".")[0] for a in node.names)
                elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                    known.add(node.id)
                elif isinstance(node, ast.ExceptHandler) and node.name:
                    known.add(node.name)
                elif isinstance(node, (ast.Global, ast.Nonlocal)):
                    known.update(node.names)
            problems += [f"{path.name}: {n.id}" for n in ast.walk(tree)
                         if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in known]
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
