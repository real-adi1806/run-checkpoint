import json
import os
import struct
import tempfile
import unittest

from run_checkpoint import check_file


def read(path, mode="rb"):
    with open(path, mode) as f:
        return f.read()


def write(path, data, mode="wb"):
    with open(path, mode) as f:
        f.write(data)


FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def fixture_names():
    return sorted(os.listdir(FIXTURES))


class WholeFilesPass(unittest.TestCase):
    def test_every_fixture_is_whole(self):
        for name in fixture_names():
            with self.subTest(name=name):
                verdict = check_file(os.path.join(FIXTURES, name))
                self.assertTrue(verdict.ok, f"{name}: {verdict.reason}")
                self.assertEqual(verdict.reason, "complete")


class CutFilesFail(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def cut(self, name, length):
        data = read(os.path.join(FIXTURES, name))
        path = os.path.join(self.tmp.name, "cut-" + name)
        with open(path, "wb") as f:
            f.write(data[:length])
        return path

    def test_every_fixture_cut_short_is_caught(self):
        for name in fixture_names():
            size = os.path.getsize(os.path.join(FIXTURES, name))
            # JSONL cut exactly at a line end is a valid shorter file, so cut inside the last line
            points = [5, size // 4, size // 2, (3 * size) // 4, size - (6 if name.endswith(".jsonl") else 1)]
            for n in points:
                with self.subTest(name=name, length=n):
                    verdict = check_file(self.cut(name, n))
                    self.assertFalse(verdict.ok, f"{name} cut to {n} of {size} passed: {verdict.reason}")


class EdgeCases(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, data):
        path = os.path.join(self.tmp.name, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def test_missing_file(self):
        verdict = check_file(os.path.join(self.tmp.name, "nope.png"))
        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.kind, "missing")

    def test_empty_file_fails_unless_allowed(self):
        path = self.write("empty.txt", b"")
        self.assertFalse(check_file(path).ok)
        self.assertTrue(check_file(path, allow_empty=True).ok)

    def test_extension_without_matching_bytes_fails(self):
        verdict = check_file(self.write("frame.png", b"hello, not a png"))
        self.assertFalse(verdict.ok)
        self.assertIn("does not start like a png", verdict.reason)

    def test_plain_text_is_hash_only(self):
        verdict = check_file(self.write("notes.txt", b"some text"))
        self.assertTrue(verdict.ok)
        self.assertIn("hash only", verdict.reason)

    def test_json_cut_mid_value_fails(self):
        for text in (b'{"a": [1, 2', b'{"answer": "the model stopped mid-sent', b'[{"id": 1}, {"id"'):
            with self.subTest(text=text):
                self.assertFalse(check_file(self.write("out.json", text)).ok)

    def test_json_with_trailing_comma_is_whole_but_noted(self):
        verdict = check_file(self.write("settings.json", b'{"a": 1, "b": [1, 2,], }'))
        self.assertTrue(verdict.ok)
        self.assertIn("not strict JSON", verdict.reason)

    def test_json_utf16_with_bom_parses(self):
        verdict = check_file(self.write("u16.json", json.dumps({"k": "v"}).encode("utf-16")))
        self.assertTrue(verdict.ok)
        self.assertEqual(verdict.reason, "complete")

    def test_jsonl_last_line_cut_fails_middle_bad_line_noted(self):
        self.assertFalse(check_file(self.write("a.jsonl", b'{"i": 1}\n{"i": 2}\n{"i": 3')).ok)
        verdict = check_file(self.write("b.jsonl", b'{"i": 1}\nnot json\n{"i": 3}\n'))
        self.assertTrue(verdict.ok)
        self.assertIn("1 line(s)", verdict.reason)

    def test_wav_with_unfilled_size_field_fails(self):
        header = b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVEfmt " + b"\x00" * 40
        verdict = check_file(self.write("live.wav", header))
        self.assertFalse(verdict.ok)
        self.assertIn("never filled in", verdict.reason)

    def test_mp4_without_media_data_fails(self):
        data = read(os.path.join(FIXTURES, "clip-faststart.mp4"))
        mdat = data.index(b"mdat") - 4  # faststart: moov first, then mdat
        verdict = check_file(self.write("nomdat.mp4", data[:mdat]))
        self.assertFalse(verdict.ok)
        self.assertIn("media data cut off", verdict.reason)

    def test_png_with_bad_checksum_fails(self):
        data = bytearray(read(os.path.join(FIXTURES, "pattern.png")))
        data[40] ^= 0xFF
        self.assertFalse(check_file(self.write("flip.png", bytes(data))).ok)


def _linearized_pdf():
    """A small PDF shaped like a linearized one: an early %%EOF, then more than 2 KB of body."""
    first = b"%PDF-1.4\n1 0 obj\n<< /Linearized 1 /L {total} >>\nendobj\nstartxref\n0\n%%EOF\n"
    body = b"".join(b"%d 0 obj\n<< /Length 0 >>\nendobj\n" % n for n in range(2, 200))
    tail = b"startxref\n9\n%%EOF\n"
    total = len(first.replace(b"{total}", b"000000")) + len(body) + len(tail)
    return first.replace(b"{total}", b"%06d" % total) + body + tail


class PdfEarlyEofTests(unittest.TestCase):
    """Regression: a cut a few bytes after an early %%EOF used to pass as a whole PDF."""

    def check_bytes(self, data):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "a.pdf")
            write(path, data)
            return check_file(path)

    def test_whole_linearized_pdf_passes(self):
        self.assertTrue(self.check_bytes(_linearized_pdf()).ok)

    def test_cut_just_after_the_early_eof_is_caught(self):
        data = _linearized_pdf()
        first_eof = data.index(b"%%EOF") + 5
        for cut in range(first_eof, len(data) - 6, 37):
            self.assertFalse(self.check_bytes(data[:cut]).ok, f"cut at {cut} passed")

    def test_cut_inside_the_last_two_kb_after_an_early_eof_is_caught(self):
        # an early %%EOF within 2,048 bytes of the cut, with body bytes after it
        data = b"%PDF-1.4\n" + b"x" * 3000 + b"startxref\n0\n%%EOF\n" + b"y" * 500
        self.assertFalse(self.check_bytes(data).ok)

    def test_pdf_with_an_appended_update_still_passes(self):
        data = _linearized_pdf() + b"startxref\n99\n%%EOF\n"
        self.assertTrue(self.check_bytes(data).ok)


if __name__ == "__main__":
    unittest.main()
