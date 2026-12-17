from contextlib import nullcontext
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from binus_failsafe import __main__ as cli


class ReadOnlySyncTests(unittest.TestCase):
    def test_read_only_cli_bypasses_post_sync_dispatch(self):
        settings=SimpleNamespace()
        directory=Path(tempfile.gettempdir())
        with patch.object(sys,"argv",["binus","sync","--read-only"]), \
             patch.object(cli,"load_settings",return_value=settings), \
             patch.object(cli,"private_root",return_value=directory), \
             patch.object(cli,"execution_lock",side_effect=lambda *a,**k:nullcontext()), \
             patch.object(cli,"sync",return_value=3) as run_sync, \
             patch.object(cli,"database",side_effect=AssertionError("read-only sync must bypass dispatch DB work")), \
             patch.object(cli,"dispatch",side_effect=AssertionError("read-only sync must bypass dispatch")):
            self.assertEqual(cli.main(),3)
        run_sync.assert_called_once_with(directory,settings,read_only=True)



if __name__=="__main__":
    unittest.main()
