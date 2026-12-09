import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest


def read(path, mode="rb"):
    with open(path, mode) as f:
        return f.read()


def write(path, data, mode="wb"):
    with open(path, mode) as f:
        f.write(data)


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PNG = os.path.join(os.path.dirname(__file__), "fixtures", "pattern.png")


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = {**os.environ, "PYTHONPATH": ROOT}

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "run_checkpoint", *args], cwd=self.tmp,
                              env=self.env, capture_output=True, text=True)

    def counting_step(self, key="s1", out="out.png", source=PNG):
        """A step that copies a PNG and counts how many times it really ran."""
        code = (f"import shutil; shutil.copy({source!r}, {out!r}); "
                "open('count', 'a').write('x')")
        return self.cli("run", "state", key, "--out", out, "--", sys.executable, "-c", code)

    def runs(self):
        path = os.path.join(self.tmp, "count")
        return len(read(path, "r")) if os.path.exists(path) else 0

    def test_check_exit_codes(self):
        self.assertEqual(self.cli("check", PNG).returncode, 0)
        broken = os.path.join(self.tmp, "cut.png")
        write(broken, read(PNG)[:100])
        result = self.cli("check", PNG, broken)
        self.assertEqual(result.returncode, 1)
        self.assertIn("BAD", result.stdout)

    def test_run_skips_the_second_time(self):
        self.assertEqual(self.counting_step().returncode, 0)
        second = self.counting_step()
        self.assertEqual(second.returncode, 0)
        self.assertIn("skip s1", second.stderr)
        self.assertEqual(self.runs(), 1)

    def test_failed_command_is_not_marked(self):
        result = self.cli("run", "state", "bad", "--", sys.executable, "-c", "raise SystemExit(7)")
        self.assertEqual(result.returncode, 7)
        self.assertEqual(self.cli("status", "state", "--json").returncode, 2)  # no ledger yet

    def test_exit_zero_with_half_written_output_is_not_marked(self):
        cut = os.path.join(self.tmp, "cut.png")
        write(cut, read(PNG)[:120])
        result = self.counting_step(source=cut)
        self.assertEqual(result.returncode, 3)
        self.assertIn("not marked", result.stderr)
        self.counting_step(source=cut)
        self.assertEqual(self.runs(), 2)

    def test_changed_command_reruns(self):
        self.counting_step(out="a.png")
        self.counting_step(out="b.png")  # same key, different command line
        self.assertEqual(self.runs(), 2)

    def test_status_verify_and_damage(self):
        self.counting_step()
        status = json.loads(self.cli("status", "state", "--json").stdout)
        self.assertEqual(status["steps"], 1)
        self.assertEqual(self.cli("verify", "state").returncode, 0)
        with open(os.path.join(self.tmp, "out.png"), "r+b") as f:
            f.truncate(50)
        result = self.cli("verify", "state")
        self.assertEqual(result.returncode, 1)
        self.assertIn("would redo s1", result.stdout)
        self.counting_step()
        self.assertEqual(self.runs(), 2)

    def test_forget(self):
        self.counting_step()
        self.cli("forget", "state", "s1")
        self.counting_step()
        self.assertEqual(self.runs(), 2)

    def test_run_needs_a_command(self):
        self.assertEqual(self.cli("run", "state", "s1").returncode, 2)


class CheckFolderTests(unittest.TestCase):
    def test_check_on_a_folder_reports_bad_instead_of_crashing(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run([sys.executable, "-m", "run_checkpoint", "check", tmp],
                                    capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("BAD", result.stdout)


if __name__ == "__main__":
    unittest.main()
