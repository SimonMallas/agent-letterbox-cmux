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
from envelopes import HeaderError, MAX_HEADER, MAX_LINE, read_header


def sized_header(size):
    opening = b"---\nid: a\n"
    closing = b"---\n"
    payload = size - len(opening) - len(closing)
    count = (payload + MAX_LINE - 1) // MAX_LINE
    overhead = len(b"f00000000: \n")
    values = payload - count * overhead
    each, extra = divmod(values, count)
    assert each <= MAX_LINE - overhead
    parts = [opening]
    for index in range(count):
        length = each + (index < extra)
        parts.append(b"f" + f"{index:08d}".encode() + b": " + b"x" * length + b"\n")
    parts.append(closing)
    result = b"".join(parts)
    assert len(result) == size
    return result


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
        data = header + b"BODY-MUST-NOT-BE-PARSED"
        fd = self.write(data)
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
        self.assertEqual(calls, [(len(data), 0)])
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

    def test_total_header_limit_boundaries(self):
        for size in (MAX_HEADER, MAX_HEADER + 1, MAX_HEADER + 2):
            with self.subTest(size=size):
                fd = self.write(sized_header(size))
                reader = scanner._DigestReader(fd)
                if size == MAX_HEADER:
                    self.assertEqual(read_header(reader)["id"], "a")
                else:
                    with self.assertRaises(HeaderError) as caught:
                        read_header(reader)
                    self.assertEqual(str(caught.exception), "header_limit")
                os.close(fd)

    def test_line_limit_boundaries_with_lf_and_crlf(self):
        for ending in (b"\n", b"\r\n"):
            for extra in (0, 1):
                with self.subTest(ending=ending, extra=extra):
                    value = b"a" * (MAX_LINE - len(b"id: ") - len(ending) + extra)
                    fd = self.write(b"---\nid: " + value + ending + b"---\n")
                    reader = scanner._DigestReader(fd)
                    if extra == 0:
                        self.assertEqual(read_header(reader), {"id": value.decode()})
                    else:
                        with self.assertRaises(HeaderError) as caught:
                            read_header(reader)
                        self.assertEqual(str(caught.exception), "header_limit")
                    os.close(fd)

    def test_closing_delimiter_at_eof_without_newline(self):
        fd = self.write(b"---\nid: a\n---")
        reader = scanner._DigestReader(fd)
        self.assertEqual(read_header(reader), {"id": "a"})
        self.assertEqual(reader.digest.digest(), hashlib.sha256(b"---\nid: a\n---").digest())
        os.close(fd)

    def test_short_preads_match_a_full_read(self):
        data = sized_header(MAX_HEADER)
        fd = self.write(data)
        expected = scanner._DigestReader(fd)
        expected_fields = read_header(expected)
        os.close(fd)
        fd = os.open(self.path, os.O_RDONLY)
        calls = []

        def short_pread(fd, size, offset):
            calls.append((size, offset))
            return real_pread(fd, min(size, 17), offset)

        real_pread = os.pread
        with patch.object(scanner.os, "pread", side_effect=short_pread):
            actual = scanner._DigestReader(fd)
        os.close(fd)
        self.assertGreater(len(calls), 1)
        self.assertEqual(actual.data, data)
        self.assertEqual(read_header(actual), expected_fields)
        self.assertEqual(actual.digest.digest(), expected.digest.digest())


if __name__ == "__main__":
    unittest.main()
