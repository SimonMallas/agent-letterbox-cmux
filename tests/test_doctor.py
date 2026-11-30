import importlib.util
import json
import os
from pathlib import Path
import tempfile
import sys
import time
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('doctor', Path(__file__).resolve().parents[1] / 'lib/doctor/doctor.py')
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.box = self.tmp.name
        self.registry = Path(self.box) / 'cmux-agents.tsv'
        self.registry.write_text('alpha\tsurface:23\twhen\n')
        self.env = patch.dict(os.environ, {'LETTERBOX_CMUX_REGISTRY': str(self.registry)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def probe(self, caller, tree):
        with patch.object(d, 'run', side_effect=[caller, tree] if caller else [caller]):
            return d.registration(self.box, 'alpha')

    def test_registration_observations(self):
        caller = json.dumps({'caller': {'surface_ref': 'surface:23'}})
        other = json.dumps({'caller': {'surface_ref': 'surface:24'}})
        self.assertEqual(self.probe(caller, 'surface:23'), 'ok')
        self.assertIn('mismatch', self.probe(other, 'surface:23 surface:24'))
        self.assertIn('stale', self.probe(caller, 'surface:230'))
        self.assertIn('unknown', self.probe(caller, ''))
        self.assertIn('unknown', self.probe(None, 'surface:23'))
        self.registry.write_text('alpha\tsurface:23\nalpha\tsurface:24\n')
        self.assertIn('unknown', self.probe(caller, 'surface:23'))

    def test_desk_health_is_validated(self):
        with patch.object(d.shutil, 'which', return_value='/fake/letterbox-desk'):
            with patch.object(d, 'run', return_value=json.dumps({'schema': 'letterbox-desk.health.v1', 'listener': 'running', 'ring': 'cannot_ring', 'pin': 'ok'})):
                self.assertIn('cannot_ring', d.desk())
            with patch.object(d, 'run', return_value='{}'):
                self.assertIn('unknown', d.desk())
        with patch.object(d.shutil, 'which', return_value=None):
            self.assertIn('installation unknown', d.desk())

    def test_fifo_registry_is_not_read(self):
        self.registry.unlink()
        os.mkfifo(self.registry)
        caller = json.dumps({'caller': {'surface_ref': 'surface:23'}})
        with patch.object(d, 'run', return_value=caller):
            self.assertIn('unknown', d.registration(self.box, 'alpha'))

    def test_timeout_returns_unknown_input(self):
        start = time.monotonic()
        self.assertIsNone(d.run([sys.executable, '-c', 'import subprocess,time; subprocess.Popen(["sleep","20"]); time.sleep(20)']))
        self.assertLess(time.monotonic() - start, 3.0)

    def test_oversized_probe_output_is_rejected(self):
        self.assertIsNone(d.run([sys.executable, '-c', 'print("x" * 2000000)']))


if __name__ == '__main__':
    unittest.main()
