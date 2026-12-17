"""Exercise the native adapters using an isolated task name, worker and credential."""

import ctypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from binus_failsafe.telegram_api import credential


@unittest.skipUnless(os.name == "nt" and os.environ.get("BINUS_SYSTEM_TESTS") == "1",
                     "opt-in: touches the real Windows Credential Manager and Task Scheduler (set BINUS_SYSTEM_TESTS=1)")
class WindowsTelegramTests(unittest.TestCase):
    def test_current_user_vault_roundtrip(self):
        target = "BinusAcademicFailSafe/Test/" + uuid.uuid4().hex
        self.assertIsNone(credential(target=target))
        try:
            credential("synthetic-fixture", target=target)
            self.assertEqual(credential(target=target), "synthetic-fixture")
        finally:
            ctypes.windll.advapi32.CredDeleteW(ctypes.c_wchar_p(target), 1, 0)
        self.assertIsNone(credential(target=target))

    def test_poll_task_registration_run_interval_change_and_removal(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        helper = root / "scripts" / "task-backend.ps1"
        helper.parent.mkdir()
        base = "BINUS Telegram test " + uuid.uuid4().hex
        script = (ROOT / "scripts" / helper.name).read_text()
        helper.write_text(script.replace("$base = 'BINUS Academic Fail-Safe'", f"$base = '{base}'"))
        runtime = root / ".venv" / "Scripts"
        runtime.mkdir(parents=True)
        shutil.copy2(ROOT / ".venv/Scripts/pythonw.exe", runtime)
        shutil.copy2(ROOT / ".venv/pyvenv.cfg", runtime.parent)
        package = root / "src" / "binus_failsafe"
        package.mkdir(parents=True)
        (package / "__main__.py").write_text("from pathlib import Path\nimport sys\nPath('ran').write_text(sys.argv[1])\n")
        shell = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned"]
        def backend(*args):
            subprocess.run([*shell, "-File", str(helper), *args], check=True, capture_output=True, timeout=30)
        def inspect():
            query = (f"$t=Get-ScheduledTask -ErrorAction Stop | Where-Object TaskName -eq '{base} - Telegram'; "
                     "if ($t) { @{wake=$t.Settings.WakeToRun; interval=$t.Triggers[0].Repetition.Interval; "
                     "action=$t.Actions[0].Arguments} | ConvertTo-Json -Compress }")
            return subprocess.check_output([*shell, "-Command", query], text=True, timeout=20).strip()
        try:
            backend("Telegram", "60")
            first = json.loads(inspect())
            self.assertFalse(first["wake"])
            self.assertEqual(first["interval"], "PT1M")
            self.assertTrue(first["action"].endswith(" telegram-poll"))
            backend("RunTelegram")
            marker = root / "src" / "ran"
            for _ in range(50):
                if marker.exists():
                    break
                time.sleep(0.2)
            self.assertEqual(marker.read_text(), "telegram-poll")
            backend("Telegram", "900")
            self.assertEqual(json.loads(inspect())["interval"], "PT15M")
        finally:
            backend("Remove")
        self.assertFalse(inspect())
