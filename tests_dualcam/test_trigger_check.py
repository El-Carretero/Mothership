import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_cameras import setup_sdk, FakeFrame
from dualcam import trigger_check
from dualcam.cameras import MantaPair


class TriggerCheck(unittest.TestCase):
    def run_check(self, premature=False):
        sdk, _, a, b = setup_sdk()
        real_arm=MantaPair.arm
        quiet_requests=[]
        def fast_arm(pair, quiet_seconds):
            quiet_requests.append(quiet_seconds)
            return real_arm(pair, quiet_seconds=.25)
        logs=[]
        def output(message,**kwargs):
            logs.append(str(message))
            if str(message).startswith('READY:'):
                for i in range(1,6):
                    for cam in (a,b):cam.emit(FakeFrame(frame_id=i,timestamp=i*20000000))
        if premature:
            start=a.prepare_capture_only
            def early(handler,buffer_count):
                start(handler,buffer_count)
                a.emit(FakeFrame())
            a.prepare_capture_only=early
        with tempfile.TemporaryDirectory() as directory:
            with patch('dualcam.cameras._load_sdk',return_value=sdk), \
                 patch.object(MantaPair,'arm',fast_arm),patch('builtins.print',output):
                code=trigger_check.main(['--output',directory])
            report=json.loads(next(Path(directory).rglob('diagnostics.json')).read_text())
            return code,report,logs,quiet_requests

    def test_both_camera_sequences_are_saved_after_quiet_check(self):
        code,report,logs,quiet=self.run_check()
        self.assertEqual(code,0)
        self.assertEqual(quiet,[5])
        self.assertTrue(report['quiet_check_passed'])
        self.assertEqual(report['received'],dict(nomarski=5,mach_zehnder=5))
        self.assertEqual(len(report['saved']),10)
        self.assertEqual(report['dg_commands_sent'],0)
        self.assertTrue(any(s.startswith('PASS:') for s in logs))

    def test_pretrigger_frame_fails_without_showing_ready_or_losing_diagnostics(self):
        code,report,logs,_=self.run_check(premature=True)
        self.assertEqual(code,1)
        self.assertFalse(report.get('quiet_check_passed',False))
        self.assertIn('before the DG trigger',report['error'])
        self.assertFalse(any(s.startswith('READY:') or s.startswith('PASS:') for s in logs))
        self.assertEqual(report['dg_commands_sent'],0)
        self.assertEqual(len(report['saved']),1)


if __name__=='__main__':unittest.main()
