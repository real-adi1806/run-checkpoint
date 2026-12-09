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


# How the Matroska, WebM and CAF fixtures were made (ffmpeg 9.0.2):
#   clip.mkv       ffmpeg -f lavfi -i testsrc2=size=64x48:rate=10 -t 1 -c:v libx264 -preset veryfast
#                  -pix_fmt yuv420p -g 5 -cluster_time_limit 200 clip.mkv
#   clip.webm      the same input, -c:v libvpx-vp9 -b:v 50k -g 5 -cluster_time_limit 200 clip.webm
#   clip-live.mkv  the clip.mkv command writing to a pipe (-f matroska - > clip-live.mkv), so the
#                  Segment size is never filled in, as a live writer leaves it
#   recorder.webm  1.6 s of a 64x48 canvas recorded with MediaRecorder (VP8) in headless Chromium 151:
#                  Segment and Cluster sizes are both unknown
#   tone.caf       ffmpeg -f lavfi -i sine=frequency=440:sample_rate=8000 -t 0.5 -c:a pcm_s16le tone.caf
MATROSKA = ("clip.mkv", "clip.webm", "clip-live.mkv", "recorder.webm")
RECORDER_CLUSTER_BODY = 136  # recorder.webm: first byte after its only Cluster header
RECORDER_BLOCK_EDGE = 597  # recorder.webm: where its third BlockGroup starts


def _unfill_segment_size(data):
    """Set the Segment size to 'unknown', as ffmpeg leaves it until the run ends."""
    at = data.index(b"\x18\x53\x80\x67") + 4
    assert data[at] == 0x01, "fixture should use an 8-byte Segment size"
    return data[:at] + b"\x01" + b"\xff" * 7 + data[at + 8:]


class MatroskaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, name, data):
        path = os.path.join(self.tmp.name, name)
        write(path, data)
        return check_file(path)

    def test_kind_comes_from_the_doctype(self):
        for name, kind in (("clip.mkv", "mkv"), ("clip.webm", "webm"), ("recorder.webm", "webm")):
            with self.subTest(name=name):
                self.assertEqual(check_file(os.path.join(FIXTURES, name)).kind, kind)

    def test_cut_at_10_50_90_percent_and_in_the_last_bytes_fails(self):
        for name in MATROSKA:
            data = read(os.path.join(FIXTURES, name))
            size = len(data)
            for n in (size // 10, size // 2, size * 9 // 10, size - 3, size - 2, size - 1):
                with self.subTest(name=name, length=n):
                    verdict = self.check("cut-" + name, data[:n])
                    self.assertFalse(verdict.ok, f"{name} cut to {n} of {size} passed")

    def test_writer_killed_before_filling_in_the_segment_size_is_caught(self):
        # What ffmpeg leaves on SIGKILL: Segment size still unknown, last Cluster half written.
        for name in ("clip.mkv", "clip.webm"):
            data = _unfill_segment_size(read(os.path.join(FIXTURES, name)))
            last_cluster = data.rindex(b"\x1f\x43\xb6\x75")
            with self.subTest(name=name):
                verdict = self.check(name, data[:last_cluster + 40])
                self.assertFalse(verdict.ok)
                self.assertIn("Cluster runs past the end of the file", verdict.reason)

    def test_writer_killed_before_any_cluster_is_caught(self):
        data = _unfill_segment_size(read(os.path.join(FIXTURES, "clip.mkv")))
        first_cluster = data.index(b"\x1f\x43\xb6\x75")
        verdict = self.check("header-only.mkv", data[:first_cluster])
        self.assertFalse(verdict.ok)
        self.assertIn("no Cluster", verdict.reason)

    def test_recorder_cut_inside_a_block_or_after_the_cluster_header_fails(self):
        data = read(os.path.join(FIXTURES, "recorder.webm"))
        for n in (RECORDER_CLUSTER_BODY, RECORDER_BLOCK_EDGE + 50):
            with self.subTest(length=n):
                self.assertFalse(self.check("rec.webm", data[:n]).ok)

    def test_known_limit_a_live_file_cut_between_elements_looks_whole(self):
        # Sizes are unknown, so nothing says more should follow. The README lists this limit.
        unfilled = _unfill_segment_size(read(os.path.join(FIXTURES, "clip.mkv")))
        recorder = read(os.path.join(FIXTURES, "recorder.webm"))
        self.assertTrue(self.check("a.mkv", unfilled).ok)
        self.assertTrue(self.check("b.mkv", unfilled[:unfilled.rindex(b"\x1f\x43\xb6\x75")]).ok)
        self.assertTrue(self.check("c.webm", recorder[:RECORDER_BLOCK_EDGE]).ok)

    def test_two_files_joined_end_to_end_pass(self):
        live = read(os.path.join(FIXTURES, "clip-live.mkv"))
        sized = read(os.path.join(FIXTURES, "clip.mkv"))
        self.assertTrue(self.check("joined.mkv", sized + live).ok)
        self.assertTrue(self.check("joined2.mkv", live + sized).ok)

    def test_mkv_name_without_matroska_bytes_fails(self):
        verdict = self.check("clip.mkv", b"not a video at all")
        self.assertFalse(verdict.ok)
        self.assertIn("does not start like a mkv", verdict.reason)


class CafTests(unittest.TestCase):
    """Regression: 16 whole CAF files named .wav were flagged as cut short."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = read(os.path.join(FIXTURES, "tone.caf"))

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, name, data):
        path = os.path.join(self.tmp.name, name)
        write(path, data)
        return check_file(path)

    def test_caf_named_wav_is_checked_as_caf(self):
        verdict = self.check("ping.wav", self.data)
        self.assertTrue(verdict.ok, verdict.reason)
        self.assertEqual(verdict.kind, "caf")
        self.assertFalse(self.check("ping.wav", self.data[:-10]).ok)

    def test_data_size_of_minus_one_runs_to_the_end(self):
        at = self.data.index(b"data")
        verdict = self.check("live.caf", self.data[:at + 4] + struct.pack(">q", -1) + self.data[at + 12:])
        self.assertTrue(verdict.ok, verdict.reason)
        self.assertIn("cannot be seen", verdict.reason)

    def test_pad_byte_after_an_odd_chunk_is_allowed(self):
        tail = b"info" + struct.pack(">q", 5) + b"abcde"
        free = b"free" + struct.pack(">q", 4) + b"\x00" * 4
        self.assertTrue(self.check("a.caf", self.data + tail + b"\x00" + free).ok)
        self.assertTrue(self.check("b.caf", self.data + tail + b"\x00").ok)
        self.assertFalse(self.check("c.caf", self.data + tail[:-2]).ok)

    def test_flac_named_caf_is_not_taken_for_a_cut_file(self):
        verdict = self.check("announce.caf", b"fLaC\x00\x00\x00\x22" + b"\x00" * 40)
        self.assertTrue(verdict.ok)
        self.assertEqual(verdict.kind, "flac")


if __name__ == "__main__":
    unittest.main()
