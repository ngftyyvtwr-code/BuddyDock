import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock
from core.engine import Engine


class ResponsivenessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.backend = Mock()
        self.engine = Engine(Path(tmp.name) / 'state.json', l3_provider=self.backend, work_root=tmp.name)

    def test_ui_skips_busy_snapshot_and_recovers(self):
        entered = threading.Event()
        finish = threading.Event()
        def task():
            with self.engine.lock:
                entered.set()
                finish.wait(5)
        t = threading.Thread(target=task)
        t.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertIsNone(self.engine.try_snapshot())
        finally:
            finish.set()
            t.join()
        self.assertEqual(self.engine.try_snapshot(), self.engine.snapshot())

    def test_slow_probe_allows_snapshot_and_does_not_restore_expired_cache(self):
        entered = threading.Event()
        finish = threading.Event()
        def probe():
            entered.set()
            finish.wait(5)
            return dict(available=False, error='', path='', version='old')
        self.backend.detect.side_effect = probe
        t = threading.Thread(target=self.engine.environment_info)
        t.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertIsNotNone(self.engine.try_snapshot())
            with self.engine.lock:
                self.engine._invalidate_env_locked()
        finally:
            finish.set()
            t.join()
        self.assertIsNone(self.engine._env_cache)
        self.engine.environment_info()
        self.assertEqual(self.backend.detect.call_count, 2)

    def test_environment_result_separate_from_cache(self):
        self.backend.detect.return_value = dict(available=True, error='', path='', version='7')
        self.backend.list_vms.return_value = ['vm']
        self.engine.environment_info()['l3']['detected_vms'].clear()
        self.assertEqual(self.engine.environment_info()['l3']['detected_vms'], ['vm'])
        self.backend.detect.assert_called_once()
