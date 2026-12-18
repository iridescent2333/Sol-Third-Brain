import sys,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import bili_noon as b

class QueueRecovery(unittest.TestCase):
    def test_retry(self):
        e=PermissionError()
        e.winerror=5
        with patch.object(b.time,"sleep"),patch.object(b,"save",side_effect=[e,None]) as f:
            b.save_queue({})
            self.assertEqual(f.call_count,2)
        with patch.object(b.time,"sleep"),patch.object(b,"save",side_effect=e) as f:
            with self.assertRaises(PermissionError): b.save_queue({})
            self.assertEqual(f.call_count,3)

    def test_snapshot(self):
        run={}
        with patch.object(b,"read",return_value={"queue":{"a":{"status":"fetching"}}}):
            b.failed_snapshot(run)
            self.assertEqual(run["remaining_queue"],1)
        with patch.object(b,"read",return_value=None):
            b.failed_snapshot(run)
            self.assertIsNone(run["remaining_queue"])
