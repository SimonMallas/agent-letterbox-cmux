import os
from pathlib import Path
import subprocess
import tempfile
import unittest

BIN = Path(__file__).resolve().parents[1] / 'bin/letterbox'

class DeskDispatch(unittest.TestCase):
    def test_launch_update_and_exit_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            launcher = Path(tmp, 'letterbox-desk')
            launcher.write_text('#!/bin/sh\nprintf "<%s>\\n" "$@"\nexit 37\n')
            launcher.chmod(0o755)
            env = dict(os.environ, PATH=tmp + os.pathsep + os.environ.get('PATH', ''))
            for args, expected in [([], '<launch>\n'), (['update'], '<update>\n'), (['update', '--yes'], '<update>\n<--yes>\n')]:
                p = subprocess.run([str(BIN), 'desk', *args], env=env, capture_output=True, text=True)
                self.assertEqual(p.returncode, 37)
                self.assertEqual(p.stdout, expected)
            p = subprocess.run([str(BIN), 'desk', 'update', '--bogus'], env=env, capture_output=True, text=True)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn('usage: letterbox desk', p.stderr)

    def test_missing_launcher_is_explained(self):
        with tempfile.TemporaryDirectory() as tmp:
            # The helper's shebang uses env bash; provide only its required base tools.
            for name in ('bash', 'dirname'):
                found = subprocess.check_output(['/usr/bin/which', name], text=True).strip()
                os.symlink(found, Path(tmp, name))
            p = subprocess.run([str(BIN), 'desk'], env=dict(os.environ, PATH=tmp), capture_output=True, text=True)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn('launcher not found on PATH', p.stderr)
            self.assertIn('github.com/SimonMallas/letterbox-desk', p.stderr)

if __name__ == '__main__':
    unittest.main()
