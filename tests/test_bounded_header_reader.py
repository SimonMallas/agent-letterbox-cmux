import hashlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib/query"))
import scanner
from envelopes import HeaderError, MAX_HEADER, read_header


class BoundedHeaderReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "letter.md"

    def write(self, data):
        self.path.write_bytes(data)
        return os.open(self.path, os.O_RDONLY)

    def test_one_pread_and_only_header_lines_are_returned(self):
        header = b"---\nid: a\n---\n"
        fd = self.write(header + b"BODY-MUST-NOT-BE-PARSED")
        calls = []

        def counted_pread(fd, size, offset):
            calls.append((size, offset))
            return real_pread(fd, size, offset)

        real_pread = os.pread
        with patch.object(scanner.os, "pread", side_effect=counted_pread):
            reader = scanner._DigestReader(fd)
            fields = read_header(reader)
        os.close(fd)

        self.assertEqual(fields, {"id": "a"})
        self.assertEqual(calls, [(MAX_HEADER + 1, 0)])
        self.assertEqual(reader.digest.digest(), hashlib.sha256(header).digest())

    def test_pread_leaves_the_file_offset_unchanged(self):
        fd = self.write(b"---\nid: a\n---\nbody\n")
        scanner._DigestReader(fd)
        self.assertEqual(os.lseek(fd, 0, os.SEEK_CUR), 0)
        os.close(fd)

    def test_body_nul_does_not_affect_header_parsing(self):
        header = b"---\nid: a\n---\n"
        fd = self.write(header + b"body\x00bytes\n")
        reader = scanner._DigestReader(fd)
        self.assertEqual(read_header(reader), {"id": "a"})
        self.assertEqual(reader.digest.digest(), hashlib.sha256(header).digest())
        os.close(fd)

    def test_header_over_the_limit_is_refused(self):
        fd = self.write(b"---\n" + b"x" * (MAX_HEADER + 1))
        with self.assertRaises(HeaderError) as caught:
            read_header(scanner._DigestReader(fd))
        os.close(fd)
        self.assertEqual(str(caught.exception), "header_limit")

    def test_a_reread_observes_new_bytes(self):
        fd = self.write(b"---\nid: before\n---\n")
        first = read_header(scanner._DigestReader(fd))
        os.close(fd)
        self.path.write_bytes(b"---\nid: after\n---\n")
        fd = os.open(self.path, os.O_RDONLY)
        second = read_header(scanner._DigestReader(fd))
        os.close(fd)
        self.assertEqual((first, second), ({"id": "before"}, {"id": "after"}))


if __name__ == "__main__":
    unittest.main()
