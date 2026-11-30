import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

base = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('doctor', base / 'lib/doctor/doctor.py')
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)

class BridgeContract(unittest.TestCase):
    def test_explicit_configuration_and_schema(self):
        with tempfile.TemporaryDirectory() as root:
            binary = Path(root, 'alb')
            binary.write_text('#!/bin/sh\nexit 0\n')
            binary.chmod(0o755)
            env = {'ALB_BINARY': str(binary), 'ALB_ROOT': root}
            with patch.dict(os.environ, env, clear=True):
                for state, age, want in [('running', 7, 'running; heartbeat 7s ago'), ('down', 700, 'down; heartbeat 700s ago'), ('not_installed', None, 'not_installed; heartbeat age unknown'), ('unknown', None, 'unknown; heartbeat age unknown')]:
                    with patch.object(d, 'run', return_value=json.dumps({'schema': 'alb.health.v1', 'state': state, 'heartbeat_age_seconds': age})) as run:
                        self.assertEqual(want, d.bridge())
                        run.assert_called_once_with([str(binary), '--health', '--json', '--root', root])
                for bad in ['{}', json.dumps({'schema':'alb.health.v1','state':'running','heartbeat_age_seconds':True}), None]:
                    with patch.object(d, 'run', return_value=bad):
                        self.assertIn('unknown', d.bridge())
            with patch.dict(os.environ, {'ALB_ROOT': root, 'ALB_BINARY': 'alb'}, clear=True):
                with patch.object(d, 'run') as run:
                    self.assertIn('unknown', d.bridge())
                    run.assert_not_called()

if __name__ == '__main__':
    unittest.main()
