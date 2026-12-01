"""Synthetic checks for conservative batch paths and fallback semantics."""
import os
import shutil
import threading
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / 'bin/letterbox'
HELPER = ROOT / 'lib/fast/fastpath.py'
ID = '2020-01-01T120000-alpha-request-one-1234abcd'


class HotPathTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name).resolve()
        self.box = self.work / 'box'
        for seat in ('alpha', 'beta'):
            for folder in ('inbox', 'processed'):
                (self.box / seat / folder).mkdir(parents=True)
        self.letter = self.box / 'beta' / 'inbox' / (ID + '.md')
        self.write(self.letter, ID)
        self.env = dict(os.environ, LETTERBOX_DIR=str(self.box), LETTERBOX_AGENT='alpha',
                        LETTERBOX_DOORBELL='/nonexistent-test-adapter',
                        LETTERBOX_CHECK_STALE_DAYS='99999', LC_ALL='C')

    def write(self, path, ident, *, closed=True):
        path.write_text('---\nid: ' + ident + '\nfrom: alpha\nto: beta\ntype: request\n'
                        'requires_ack: true\n' + ('---\n' if closed else '') + 'body\n')

    def run_cli(self, *args, env=None):
        return subprocess.run([str(CLI), *args], env=env or self.env, capture_output=True, text=True, timeout=20)

    def helper(self, *args):
        return subprocess.run([sys.executable, '-I', '-B', str(HELPER), *map(str, args)],
                              env=self.env, capture_output=True, text=True, timeout=20)

    def test_check_fast_matches_output_with_ack_progress(self):
        (Path(str(self.letter) + '.ack')).write_text('acked_at: 2020-01-01T12:00:00Z\nprogress: working\nprogress_at: 2020-01-01T12:00:00Z\n')
        cli = self.run_cli('check', 'beta')
        fast = self.helper('check', self.letter.parent, 'beta', str(int(time.time())), str(99999*86400), '99999', 'false')
        self.assertEqual((cli.returncode, cli.stderr), (0, ''))
        self.assertEqual(fast.returncode, 0)
        self.assertEqual(fast.stdout, cli.stdout)
        self.assertIn('[ACCEPTED]', cli.stdout)
        self.assertIn('progress: working', cli.stdout)

    def test_exact_lookup_uses_header_not_filename_and_preserves_ambiguity(self):
        alias = self.letter.with_name('alias.md')
        self.letter.rename(alias)
        fast = self.helper('resolve', self.box, ID)
        self.assertEqual((fast.returncode, fast.stdout.strip()), (0, str(alias)))
        self.assertEqual(self.run_cli('nudge', ID).returncode, 0)
        duplicate = self.box / 'alpha' / 'processed' / 'copy.md'
        self.write(duplicate, ID)
        self.assertNotEqual(self.helper('resolve', self.box, ID).returncode, 0)
        result = self.run_cli('nudge', ID)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('ambiguous', result.stderr)

    def test_exact_lookup_treats_glob_characters_in_root_as_literal(self):
        literal = self.work / 'box[1]'
        decoy = self.work / 'box1'
        self.box.rename(literal)
        for folder in ('inbox', 'processed'):
            (decoy / 'beta' / folder).mkdir(parents=True)
        self.write(decoy / 'beta' / 'inbox' / 'decoy.md', ID)
        actual = literal / 'beta' / 'inbox' / (ID + '.md')
        result = self.helper('resolve', literal, ID)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, str(actual)))

    def test_malformed_body_id_cannot_create_match(self):
        self.letter.unlink()
        self.write(self.box / 'beta' / 'inbox' / 'bad.md', ID, closed=False)
        self.assertNotEqual(self.helper('resolve', self.box, ID).returncode, 0)
        result = self.run_cli('nudge', ID)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('doorbell-outcome', result.stdout)

    def test_control_progress_falls_back_and_is_sanitized(self):
        Path(str(self.letter) + '.ack').write_bytes(b'progress: bad\x1b[31m\n')
        self.assertNotEqual(self.helper('check', self.letter.parent, 'beta', str(int(time.time())), str(99999*86400), '99999', 'false').returncode, 0)
        result = self.run_cli('check', 'beta')
        self.assertEqual(result.returncode, 0)
        self.assertNotIn('\x1b', result.stdout)
        self.assertIn('progress: bad[31m', result.stdout)

    def test_stale_order_and_recent_view(self):
        older = self.box / 'beta' / 'inbox' / 'old.md'
        old_id = '2019-01-01T120000-alpha-request-old-deadbeef'
        self.write(older, old_id)
        env = dict(self.env, LETTERBOX_CHECK_STALE_DAYS='14')
        result = self.run_cli('check', 'beta', env=env)
        self.assertEqual(result.returncode, 0)
        self.assertIn('0 live · 2 stale', result.stdout)
        self.assertLess(result.stdout.index('1234abcd'), result.stdout.index('deadbeef'))
        recent = self.run_cli('check', 'beta', '--recent', env=env)
        self.assertEqual(recent.returncode, 0)
        self.assertIn('2 stale items hidden', recent.stdout)
        self.assertNotIn('1234abcd', recent.stdout)

    def test_unicode_sender_batch_and_orphan_sidecar_fallback(self):
        self.letter.write_text(self.letter.read_text().replace('from: alpha', 'from: café'))
        direct = self.helper('check', self.letter.parent, 'beta', str(int(time.time())), str(99999*86400), '99999', 'false')
        self.assertEqual(direct.returncode, 0)
        output = self.run_cli('check', 'beta')
        self.assertEqual((direct.stdout, direct.stderr), (output.stdout, output.stderr))
        self.assertEqual(output.returncode, 0)
        self.assertIn('from: café', output.stdout)
        bindir = self.work / 'no-unicode-python'; bindir.mkdir()
        python = bindir / 'python3'; python.write_text('#!/bin/sh\nexit 127\n'); python.chmod(0o755)
        env = dict(self.env, PATH=str(bindir) + os.pathsep + self.env['PATH'])
        shell = self.run_cli('check', 'beta', env=env)
        self.assertEqual((output.returncode, output.stdout, output.stderr), (shell.returncode, shell.stdout, shell.stderr))
        orphan = self.letter.parent / 'orphan.md.ack'
        orphan.write_text('acked_at: 2020-01-01T12:00:00Z\n')
        output = self.run_cli('check', 'beta')
        self.assertIn('orphan ACK sidecar', output.stderr)

    def test_exact_lookup_matches_legacy_colonless_id_field(self):
        self.letter.unlink()
        path = self.box / 'beta' / 'inbox' / 'legacy.md'
        path.write_text('---\nid\nfrom: alpha\nto: beta\ntype: request\n---\n')
        fast = self.helper('resolve', self.box, 'id')
        self.assertEqual((fast.returncode, fast.stdout.strip()), (0, str(path)))
        self.assertEqual(self.run_cli('nudge', 'id').returncode, 0)

    def test_malformed_file_is_rendered_without_disabling_batch(self):
        bad = self.letter.parent / 'empty.md'
        bad.write_bytes(b'')
        fast = self.helper('check', self.letter.parent, 'beta', str(int(time.time())), str(99999*86400), '99999', 'false')
        self.assertEqual(fast.returncode, 0)
        self.assertIn('═══ MALFORMED  empty.md', fast.stdout)
        self.assertIn('letterbox: MALFORMED ' + str(bad), fast.stderr)
        bindir = self.work / 'bin'; bindir.mkdir()
        python = bindir / 'python3'; python.write_text('#!/bin/sh\nexit 127\n'); python.chmod(0o755)
        env = dict(self.env, PATH=str(bindir) + os.pathsep + self.env['PATH'])
        baseline = self.run_cli('check', 'beta', env=env)
        actual = self.run_cli('check', 'beta')
        self.assertEqual((actual.returncode, actual.stdout, actual.stderr), (baseline.returncode, baseline.stdout, baseline.stderr))

    def test_token_lookup_is_scoped_and_detects_collisions(self):
        self.assertEqual(self.helper('resolve', self.box, '1234abcd', 'owned-inbox', 'beta').stdout.strip(), str(self.letter))
        self.assertNotEqual(self.helper('resolve', self.box, '1234abcd', 'owned-inbox', 'alpha').returncode, 0)
        copy = self.box / 'alpha' / 'processed' / 'copy.md'
        self.write(copy, '2021-01-01T120000-alpha-info-copy-1234abcd')
        self.assertNotEqual(self.helper('resolve', self.box, '1234abcd', 'nudge', 'alpha').returncode, 0)
        self.assertEqual(self.helper('resolve', self.box, '1234abcd', 'owned-inbox', 'beta').stdout.strip(), str(self.letter))
        self.assertIn('ambiguous', self.run_cli('nudge', '1234abcd').stderr)

    def race_copy(self):
        copy = self.work / 'race-copy'
        for name in ('bin', 'lib'):
            shutil.copytree(ROOT / name, copy / name)
        helper = copy / 'lib/fast/fastpath.py'
        source = helper.read_text()
        needle = '    entries = list(os.scandir(inbox))\n'
        inject = """    entries = list(os.scandir(inbox))
    with open(os.environ['RACE_MARKER'], 'a') as marker:
        marker.write('pass\\n')
    os.unlink(os.environ['RACE_REMOVE'])
    with open(os.environ['RACE_ADD'], 'w') as added:
        added.write('---\\nid: 2021-01-01T120000-alpha-info-added-fedcba98\\nfrom: alpha\\nto: beta\\ntype: info\\nrequires_ack: false\\n---\\nbody\\n')
"""
        self.assertEqual(source.count(needle), 1)
        helper.write_text(source.replace(needle, inject))
        env = dict(self.env, RACE_MARKER=str(self.work / 'passes'), RACE_REMOVE=str(self.letter), RACE_ADD=str(self.letter.parent / 'added.md'))
        return copy, env

    def test_race_abort_emits_no_partial_output(self):
        copy, env = self.race_copy()
        (self.letter.parent / 'early-malformed.md').write_bytes(b'')
        result = subprocess.run([sys.executable, '-I', '-B', str(copy / 'lib/fast/fastpath.py'), 'check', str(self.letter.parent), 'beta', str(int(time.time())), str(99999*86400), '99999', 'false'], env=env, capture_output=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((result.stdout, result.stderr), (b'', b''))

    def test_race_restart_matches_fresh_shell_check(self):
        copy, env = self.race_copy()
        command = [str(copy / 'bin/letterbox'), 'check', 'beta']
        result = subprocess.run(command, env=env, capture_output=True, timeout=20)
        bindir = self.work / 'no-python'; bindir.mkdir()
        python = bindir / 'python3'; python.write_text('#!/bin/sh\nexit 127\n'); python.chmod(0o755)
        shell_env = dict(self.env, PATH=str(bindir) + os.pathsep + self.env['PATH'])
        fresh = self.run_cli('check', 'beta', env=shell_env)
        self.assertEqual((result.returncode, result.stdout.decode(), result.stderr.decode()), (fresh.returncode, fresh.stdout, fresh.stderr))
        self.assertIn('fedcba98', fresh.stdout)
        self.assertNotIn('1234abcd', fresh.stdout)

    def test_race_restart_is_bounded_during_churn(self):
        copy, env = self.race_copy()
        stop = threading.Event()
        churn = self.letter.parent / 'churn.md'
        def writer():
            while not stop.is_set():
                try:
                    churn.write_text('---\n')
                    churn.unlink(missing_ok=True)
                except OSError:
                    pass
        thread = threading.Thread(target=writer)
        thread.start()
        try:
            result = subprocess.run([str(copy / 'bin/letterbox'), 'check', 'beta'], env=env, capture_output=True, timeout=20)
        finally:
            stop.set(); thread.join()
        self.assertEqual(result.returncode, 0)
        self.assertEqual((self.work / 'passes').read_text(), 'pass\n')

    def test_non_utf8_output_encoding_falls_back_before_output(self):
        program = ("import runpy,sys; sys.stdout.reconfigure(encoding='ascii'); "
                   "sys.argv=[sys.argv[1], 'check', *sys.argv[2:]]; runpy.run_path(sys.argv[0], run_name='__main__')")
        args = [sys.executable, '-I', '-B', '-c', program, str(HELPER), str(self.letter.parent), 'beta', str(int(time.time())), str(99999*86400), '99999', 'false']
        result = subprocess.run(args, env=self.env, capture_output=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((result.stdout, result.stderr), (b'', b''))

    def test_missing_helper_falls_back_without_python_error(self):
        copy = self.work / 'without-helper'
        shutil.copytree(ROOT / 'bin', copy / 'bin')
        result = subprocess.run([str(copy / 'bin/letterbox'), 'check', 'beta'], env=self.env, capture_output=True, text=True, timeout=20)
        expected = self.run_cli('check', 'beta')
        self.assertEqual((result.returncode, result.stdout, result.stderr), (expected.returncode, expected.stdout, expected.stderr))
        self.assertEqual(result.stderr, '')

    def test_no_python_falls_back(self):
        expected = self.run_cli('check', 'beta')
        bindir = self.work / 'bin'; bindir.mkdir()
        python = bindir / 'python3'; python.write_text('#!/bin/sh\nexit 127\n'); python.chmod(0o755)
        env = dict(self.env, PATH=str(bindir) + os.pathsep + self.env['PATH'])
        fallback = self.run_cli('check', 'beta', env=env)
        self.assertEqual((expected.returncode, expected.stdout, expected.stderr),
                         (fallback.returncode, fallback.stdout, fallback.stderr))


    def test_complete_miss_skips_the_legacy_shell_scan(self):
        missing = '2020-01-01T120000-alpha-request-missing-deadbeef'
        for ref in (missing, 'deadbeef'):
            result = self.helper('resolve', self.box, ref, 'owned-inbox', 'alpha')
            self.assertEqual((result.returncode, result.stdout), (4, ''))

        ordinary = self.box / 'alpha/inbox/2020-01-01T120000-alpha-request-ordinary-cafebabe.md'
        self.write(ordinary, '2020-01-01T120000-alpha-request-ordinary-cafebabe')
        copy = self.work / 'miss-copy'
        for name in ('bin', 'lib'):
            shutil.copytree(ROOT / name, copy / name)
        helper = copy / 'bin/letterbox'
        source = helper.read_text()
        needle = '    for f in "$dir"/*.md; do\n'
        replacement = needle + '      printf legacy >> "$MISS_LEGACY"\n'
        self.assertEqual(source.count(needle), 1)
        helper.write_text(source.replace(needle, replacement))
        marker = self.work / 'legacy-ran'
        result = subprocess.run([str(copy / 'bin/letterbox'), 'read', missing],
                                env=dict(self.env, MISS_LEGACY=str(marker)),
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(marker.exists())

    def test_malformed_letter_defers_an_exact_miss(self):
        bad = self.box / 'alpha/inbox/bad.md'
        bad.write_bytes(b'')
        result = self.helper('resolve', self.box, 'deadbeef', 'owned-inbox', 'alpha')
        self.assertEqual(result.returncode, 3)

    def test_a_directory_change_defers_an_exact_miss(self):
        missing = '2020-01-01T120000-alpha-request-missing-deadbeef'
        copy = self.work / 'miss-race-copy'
        for name in ('bin', 'lib'):
            shutil.copytree(ROOT / name, copy / name)
        helper = copy / 'lib/fast/fastpath.py'
        source = helper.read_text()
        needle = '    if not hits:\n'
        inject = """    with open(os.environ['MISS_RACE_ADD'], 'wb') as added:
        added.write(b'---\\nid: 2020-01-01T120000-alpha-request-missing-deadbeef\\nfrom: alpha\\nto: beta\\ntype: request\\nrequires_ack: true\\n---\\nbody\\n')
"""
        self.assertEqual(source.count(needle), 1)
        helper.write_text(source.replace(needle, inject + needle))
        added = self.box / 'alpha/inbox' / (missing + '.md')
        result = subprocess.run([str(copy / 'bin/letterbox'), 'read', missing],
                                env=dict(self.env, MISS_RACE_ADD=str(added)),
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('body', result.stdout)

    def test_a_new_seat_defers_a_nudge_miss(self):
        missing = '2020-01-01T120000-alpha-request-missing-deadbeef'
        copy = self.work / 'seat-race-copy'
        for name in ('bin', 'lib'):
            shutil.copytree(ROOT / name, copy / name)
        helper = copy / 'lib/fast/fastpath.py'
        source = helper.read_text()
        needle = '    if not hits:\n'
        inject = """    os.makedirs(os.path.dirname(os.environ['MISS_RACE_ADD']), exist_ok=True)
    with open(os.environ['MISS_RACE_ADD'], 'wb') as added:
        added.write(b'---\\nid: 2020-01-01T120000-alpha-request-missing-deadbeef\\nfrom: alpha\\nto: beta\\ntype: request\\nrequires_ack: true\\n---\\nbody\\n')
"""
        self.assertEqual(source.count(needle), 1)
        helper.write_text(source.replace(needle, inject + needle))
        added = self.box / 'gamma/inbox' / (missing + '.md')
        result = subprocess.run([str(copy / 'bin/letterbox'), 'nudge', missing],
                                env=dict(self.env, MISS_RACE_ADD=str(added)),
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_an_in_place_edit_defers_an_exact_miss(self):
        missing = '2020-01-01T120000-alpha-request-missing-deadbeef'
        original = '2020-01-01T120000-alpha-request-other-cafebabe'
        edited = self.box / 'alpha/inbox' / (original + '.md')
        self.write(edited, original)
        directory_stamp = edited.parent.stat().st_mtime_ns

        copy = self.work / 'in-place-copy'
        for name in ('bin', 'lib'):
            shutil.copytree(ROOT / name, copy / name)
        helper = copy / 'lib/fast/fastpath.py'
        source = helper.read_text()
        needle = '                        data = fields(entry.path, unusual)\n'
        inject = needle + """                        if entry.path == os.fsencode(os.environ['EDIT_IN_PLACE']):
                            path = os.environ['EDIT_IN_PLACE']
                            with open(path, 'rb') as stream:
                                body = stream.read()
                            with open(path, 'wb') as stream:
                                stream.write(body.replace(b'2020-01-01T120000-alpha-request-other-cafebabe', b'2020-01-01T120000-alpha-request-missing-deadbeef'))
"""
        self.assertEqual(source.count(needle), 1)
        helper.write_text(source.replace(needle, inject))
        result = subprocess.run([str(copy / 'bin/letterbox'), 'read', missing],
                                env=dict(self.env, EDIT_IN_PLACE=str(edited)),
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('body', result.stdout)
        self.assertEqual(edited.parent.stat().st_mtime_ns, directory_stamp)

    def test_a_nul_header_is_never_found_or_rung(self):
        ident = '2020-02-01T120000-x-nul-0000aaad'
        cases = [
            ('nul-in-id', b'id: ' + ident.encode() + b'\0junk\n',
             [ident, '0000aaad', '2020-02-01T120000 · 0000aaad']),
            ('nul-in-key', b'id\0: 2020-02-01T120000-x-nk-0000aabe\n',
             ['id', 'a5614527', '2020-02-01T120000-x-nk-0000aabe']),
            ('nul-key-then-id', b'id\0x: 2020-02-01T120000-x-nk-0000aabf\nid: 2020-02-01T120000-x-nk-0000aac0\n',
             ['id', 'a5614527', '2020-02-01T120000-x-nk-0000aac0']),
            ('nul-after-colon', b'id:\0 2020-02-01T120000-x-nc-0000aac1\n',
             ['0000aac1', '2020-02-01T120000-x-nc-0000aac1']),
            ('nul-in-from', b'id: 2020-02-01T120000-x-nf-0000aac2\nfrom: al\0pha\n',
             ['0000aac2', '2020-02-01T120000-x-nf-0000aac2']),
            ('nul-before-id', b'\0id: 2020-02-01T120000-x-nb-0000aac4\n',
             ['0000aac4', '2020-02-01T120000-x-nb-0000aac4']),
        ]
        unrelated = self.helper('resolve', self.box, ID, 'nudge', 'alpha')
        self.assertEqual((unrelated.returncode, unrelated.stdout.strip()), (0, str(self.letter)))
        for name, damaged_line, refs in cases:
            with self.subTest(name):
                path = self.box / 'alpha/inbox' / (name + '.md')
                content = b'---\n' + damaged_line + b'to: beta\ntype: request\nrequires_ack: true\n---\nbody\n'
                if name == 'nul-in-from':
                    content = b'---\n' + damaged_line + b'to: beta\ntype: request\nrequires_ack: true\n---\nbody\n'
                path.write_bytes(content)
                for ref in refs:
                    for scope in ('owned-inbox', 'nudge'):
                        result = self.helper('resolve', self.box, ref, scope, 'alpha')
                        self.assertNotEqual(result.stdout.strip(), str(path))
                    for command in ('read', 'nudge'):
                        result = self.run_cli(command, ref)
                        self.assertEqual(result.returncode, 1, (name, ref, command, result.stderr))
                        self.assertNotIn('doorbell-outcome', result.stdout)
                self.assertEqual(path.read_bytes(), content)
                path.unlink()

        fence = self.box / 'alpha/inbox/nul-fence.md'
        content = b'---\nfrom: a\n---\0x\nid: 2020-02-01T120000-x-nfe-0000aac3\n---\nb\n'
        fence.write_bytes(content)
        for command in ('read', 'nudge'):
            result = self.run_cli(command, 'e3b0c442')
            self.assertEqual(result.returncode, 1)
            self.assertNotIn('doorbell-outcome', result.stdout)
        self.assertEqual(fence.read_bytes(), content)

    def test_a_damaged_id_cannot_be_filed_answered_or_rung_directly(self):
        ident = '2020-02-01T120000-x-nul-0000aaad'
        path = self.box / 'alpha/inbox/damaged.md'
        content = b'---\nid: ' + ident.encode() + b'\0junk\nfrom: alpha\nto: beta\ntype: request\nrequires_ack: true\n---\nbody\n'
        path.write_bytes(content)
        before = sorted(str(item) for item in self.box.rglob('*'))
        result = self.run_cli('file', ident)
        self.assertEqual(result.returncode, 1)
        result = subprocess.run([str(CLI), 'reply', ident, 'result', 'damaged', '--now'],
                                env=self.env, input='done\n', capture_output=True,
                                text=True, timeout=20)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn('doorbell-outcome', result.stdout)
        result = self.run_cli('ring', 'alpha', 'info', ident)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn('doorbell-outcome', result.stdout)
        result = self.run_cli('file', str(path))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(sorted(str(item) for item in self.box.rglob('*')), before)
        self.assertEqual(path.read_bytes(), content)

    def test_check_marks_a_nul_header_as_malformed(self):
        path = self.box / 'alpha/inbox/damaged.md'
        path.write_bytes(b'---\nid: 2020-02-01T120000-x-nul-0000beef\0junk\nfrom: alpha\nto: beta\ntype: request\nrequires_ack: true\n---\nbody\n')
        # Compare the raw batch renderer with the peer-inbox view, which has
        # no caller-specific registration/doorbell/notes decorations.
        result = self.run_cli('check', 'alpha', env=dict(self.env, LETTERBOX_AGENT='beta'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('MALFORMED', result.stdout)
        self.assertIn('0 message(s)', result.stdout)
        self.assertNotIn('[UNACKED]', result.stdout)
        fast = self.helper('check', path.parent, 'alpha', str(int(time.time())),
                           str(99999*86400), '99999', 'false')
        self.assertEqual((fast.returncode, fast.stdout, fast.stderr),
                         (result.returncode, result.stdout, result.stderr))

    def test_own_registration_warning_matches_fast_and_fallback(self):
        (self.box / 'alpha/inbox/damaged.md').write_bytes(
            b'---\nid: bad\0header\nfrom: alpha\nto: beta\ntype: request\n---\nbody\n')
        slow = self.work / 'slow'
        shutil.copytree(ROOT / 'bin', slow / 'bin')
        shutil.copytree(ROOT / 'lib', slow / 'lib')
        (slow / 'lib/fast/fastpath.py').unlink()
        # A missing executable is deterministic even if the test runner is
        # itself inside a live cmux session.
        mockbin = self.work / 'mockbin'
        mockbin.mkdir()
        cmux = mockbin / 'cmux'
        cmux.write_text('#!/bin/sh\nexit 1\n')
        cmux.chmod(0o755)
        env = dict(self.env, PATH=str(mockbin) + os.pathsep + os.environ.get('PATH', ''))
        for key in ('TMUX', 'TMUX_PANE', 'ZELLIJ_PANE_ID', 'ZELLIJ_SESSION_NAME', 'HERDR_ENV', 'HERDR_PANE_ID', 'REX_BLOCK'):
            env.pop(key, None)
        fast = self.run_cli('check', 'alpha', env=env)
        fallback = subprocess.run([str(slow / 'bin/letterbox'), 'check', 'alpha'],
                                  env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual((fast.returncode, fast.stdout, fast.stderr),
                         (fallback.returncode, fallback.stdout, fallback.stderr))
        self.assertNotIn('registration:', fast.stdout)
        # A missing diagnostic is unknown too: check stays quiet, doctor says so.
        (slow / 'lib/doctor/doctor.py').unlink()
        missing = subprocess.run([str(slow / 'bin/letterbox'), 'check', 'alpha'],
                                 env=env, capture_output=True, text=True, timeout=20)
        self.assertNotIn('registration:', missing.stdout)
        doctor = subprocess.run([str(slow / 'bin/letterbox'), 'doctor'],
                                env=env, capture_output=True, text=True, timeout=20)
        self.assertIn('registration: unknown (diagnostic unavailable)', doctor.stdout)

    def test_a_long_multibyte_header_is_refused_on_both_routes(self):
        ident = '2020-02-01T120000-x-long-0000aac5'
        path = self.box / 'alpha/inbox' / (ident + '.md')
        content = (b'---\nid: ' + ident.encode() + b'\nfrom: alpha\nto: beta\ntype: info\nrequires_ack: false\nnote: '
                   + 'é'.encode() * 40000 + b'\0\n---\nbody\n')
        path.write_bytes(content)
        legacy = self.work / 'long-header-legacy'
        shutil.copytree(ROOT / 'bin', legacy / 'bin')
        for locale in ('C', 'en_US.UTF-8'):
            for cli in (CLI, legacy / 'bin/letterbox'):
                for args in (['read', ident], ['nudge', ident],
                             ['ring', 'alpha', 'info', ident], ['file', str(path)]):
                    result = subprocess.run([str(cli), *args],
                                            env=dict(self.env, LC_ALL=locale),
                                            capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 1, (locale, cli, args, result.stderr))
                    self.assertNotIn('doorbell-outcome', result.stdout)
                self.assertTrue(path.exists())
        self.assertEqual(path.read_bytes(), content)

    def test_a_nul_in_the_body_does_not_affect_resolution(self):
        ident = '2020-02-01T120000-x-body-0000aaca'
        path = self.box / 'alpha/inbox/body.md'
        path.write_bytes(b'---\nid: ' + ident.encode() + b'\nfrom: alpha\nto: beta\ntype: request\nrequires_ack: true\n---\nbody\0bytes\n')
        result = self.helper('resolve', self.box, ident, 'owned-inbox', 'alpha')
        self.assertEqual((result.returncode, result.stdout.strip()), (0, str(path)))
        result = self.helper('resolve', self.box, 'deadbeef', 'owned-inbox', 'alpha')
        self.assertEqual(result.returncode, 4)

    def test_a_dangling_seat_does_not_defer_a_hit(self):
        os.symlink(self.box / 'missing-target', self.box / 'ghost')
        for ref in (ID, '1234abcd'):
            result = self.helper('resolve', self.box, ref, 'nudge', 'alpha')
            self.assertEqual((result.returncode, result.stdout.strip()), (0, str(self.letter)))
            result = self.run_cli('nudge', ref)
            self.assertEqual(result.returncode, 0, result.stderr)
        result = self.helper('resolve', self.box, 'deadbeef', 'nudge', 'alpha')
        self.assertEqual(result.returncode, 4)


if __name__ == '__main__':
    unittest.main(verbosity=2)
