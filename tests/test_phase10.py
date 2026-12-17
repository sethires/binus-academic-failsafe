from datetime import timedelta
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from binus_failsafe.state import write_private_json
from binus_failsafe.telegram_api import Bot, Rejected, TelegramError


class SystemChecks(unittest.TestCase):
    def test_cards_recovery_requires_a_fresh_success(self):
        from binus_failsafe.discovery import Reader, DiscoveryError
        for recovers in (True,False):
            page = Mock(url="https://lms.binus.ac.id/lms/course/fixture/assessment")
            reader = Reader(page,5)
            key = ("cards","fixture","")
            error = Mock(status=400,ok=False,from_service_worker=False)
            error.text.return_value = "Sequence contains no elements"
            reader.responses[key] = error
            success = Mock(status=200,ok=True,from_service_worker=False)
            success.json.return_value = {"data":["fixture"]}
            def reload(**kwargs):
                self.assertNotIn(key,reader.responses)
                reader.responses[key] = success if recovers else error
            page.reload.side_effect = reload
            if recovers:
                self.assertEqual(reader.body("cards","fixture","LEC")[0],success.json.return_value)
            else:
                with self.assertRaises(DiscoveryError):
                    reader.body("cards","fixture","LEC")
            page.reload.assert_called_once()

    def test_uncertain_telegram_replies_never_authorize_replay(self):
        bot = Bot("12345:"+"x"*30)
        for raw in (b"{}",b"[]",b'{"ok":true}',b'{"ok":1}',b" "*4_000_001):
            with patch.object(bot.opener,"open",return_value=BytesIO(raw)):
                with self.assertRaises(TelegramError) as err:
                    bot.call("sendMessage")
                self.assertNotIsInstance(err.exception,Rejected)

    def test_interrupted_state_publication_preserves_last_good_copy(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = write_private_json(folder,"latest.json",{"version":1})
        with patch("binus_failsafe.state.os.replace",side_effect=OSError):
            with self.assertRaises(OSError):
                write_private_json(folder,"latest.json",{"version":2})
        self.assertEqual(list(folder.iterdir()),[path])
        self.assertEqual(path.read_text(),'{"version": 1}')
