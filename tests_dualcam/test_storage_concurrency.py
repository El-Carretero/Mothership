import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from dualcam.config import default_config
from dualcam.engine import run_capture, run_analysis
from dualcam.storage import analysis_lock, atomic_json


class ConcurrentStorage(unittest.TestCase):
    def test_same_experiment_cannot_be_analyzed_twice_concurrently(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = default_config()
            cfg.update(backend='demo', output_root=d)
            cfg['acquisition'].update(mode='single', auto_analyze=False)
            path = run_capture(cfg, lambda e: None, threading.Event())
            before = (path / 'experiment.json').read_bytes()
            with analysis_lock(path):
                with self.assertRaisesRegex(RuntimeError, '다른 분석 작업'):
                    run_analysis(path, cfg['analysis'], lambda e: None, threading.Event())
            self.assertEqual((path / 'experiment.json').read_bytes(), before)
            self.assertFalse((path / '.analysis.lock').exists())
            # Failed preflight also releases the lock.
            with patch('dualcam.engine.load_manifest', side_effect=OSError('read denied')):
                with self.assertRaisesRegex(OSError, 'read denied'):
                    run_analysis(path, cfg['analysis'], lambda e: None, threading.Event())
            self.assertFalse((path / '.analysis.lock').exists())

    def test_cancel_before_analysis_preserves_previous_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)
            atomic_json(path / 'experiment.json', {'previous_results': 1})
            before = (path / 'experiment.json').read_bytes()
            cancel = threading.Event()
            cancel.set()
            run_analysis(path, {}, lambda e: None, cancel)
            self.assertEqual((path / 'experiment.json').read_bytes(), before)

    def test_concurrent_json_writes_keep_complete_document(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'settings.json'
            barrier = threading.Barrier(8)
            errors = []
            def write(index):
                try:
                    barrier.wait()
                    for i in range(10):
                        atomic_json(path, {'index': index, 'iteration': i, 'payload': [index] * 100})
                except Exception as exc:
                    errors.append(repr(exc))
            workers = [threading.Thread(target=write, args=(i,)) for i in range(8)]
            for w in workers: w.start()
            for w in workers: w.join()
            self.assertEqual(errors, [])
            value = json.loads(path.read_text())
            self.assertEqual(value['payload'], [value['index']] * 100)
            self.assertEqual(list(Path(d).glob('*.tmp')), [])


if __name__ == '__main__':
    unittest.main()
