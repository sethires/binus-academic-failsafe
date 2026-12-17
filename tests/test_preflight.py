"""Production isolation rules used by scripts/preflight.py. No Task Scheduler, process or production access."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import preflight

PROD = Path("C:/Work/BinusAcademicFailSafe")
EXE = "C:/Work/BinusAcademicFailSafe/.venv/Scripts/pythonw.exe"


class IsolationRuleTests(unittest.TestCase):
    def test_production_tasks_and_processes_pass(self):
        tasks = [("daily", EXE, str(PROD / "src")), ("listener", EXE.replace("/", "\\"), str(PROD / "src").replace("/", "\\"))]
        procs = [("pythonw[1]", f'"{EXE}" -E -s -m binus_failsafe.telegram_listener', EXE),
                 ("pythonw[2]", f'"{EXE}" -E -s -m binus_failsafe.telegram_listener', "C:/Python/pythonw.exe"),
                 ("python[3]", "python unrelated_script.py", "C:/Python/python.exe")]
        self.assertEqual(preflight.violations(PROD, tasks, procs), [])

    def test_a_sibling_worktree_is_not_mistaken_for_production(self):
        dev = "C:/Work/BinusAcademicFailSafe-dev"
        tasks = [("t", f"{dev}/.venv/Scripts/pythonw.exe", f"{dev}/src")]
        procs = [("python[9]", f"{dev}/.venv/Scripts/python.exe -m binus_failsafe sync", f"{dev}/.venv/Scripts/python.exe")]
        found = preflight.violations(PROD, tasks, procs)
        self.assertEqual(len(found), 2)
        self.assertTrue(found[0].startswith("task t"))

    def test_a_task_with_a_foreign_working_directory_fails(self):
        self.assertEqual(len(preflight.violations(PROD, [("t", EXE, "C:/elsewhere")], [])), 1)

    def test_case_and_separator_differences_do_not_matter(self):
        tasks = [("t", EXE.upper().replace("/", "\\"), str(PROD / "SRC").replace("/", "\\"))]
        self.assertEqual(preflight.violations(PROD, tasks, []), [])


class CheckoutStateTests(unittest.TestCase):
    def test_clean_and_dirty_checkouts_are_distinguished(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            run = lambda *a: subprocess.run(["git", "-C", folder, *a], check=True, capture_output=True)
            run("init", "-b", "master")
            run("config", "user.email", "t@example.invalid")
            run("config", "user.name", "t")
            (repo / "a.txt").write_text("x")
            run("add", "a.txt")
            run("commit", "-m", "x")
            head, branch, dirty = preflight.checkout_state(repo)
            self.assertEqual((branch, dirty), ("master", ""))
            self.assertEqual(len(head), 40)
            (repo / "a.txt").write_text("changed")
            self.assertTrue(preflight.checkout_state(repo)[2])


if __name__ == "__main__":
    unittest.main()
