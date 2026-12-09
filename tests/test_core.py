import json
import multiprocessing
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

from run_checkpoint import Checkpoint, IncompleteOutput, atomic_path, read_ledger, write_json


def read(path, mode="rb"):
    with open(path, mode) as f:
        return f.read()


def write(path, data, mode="wb"):
    with open(path, mode) as f:
        f.write(data)


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PNG = os.path.join(os.path.dirname(__file__), "fixtures", "pattern.png")


def _mark_many(directory, worker, count):
    ck = Checkpoint(directory, quiet=True, resume_cmd=False)
    for i in range(count):
        ck.mark(f"w{worker}-{i}", result={"worker": worker, "i": i})


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = os.path.join(self.tmp, "state")
        self.out = os.path.join(self.tmp, "frame.png")
        shutil.copy(PNG, self.out)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def ck(self, **kw):
        kw.setdefault("quiet", True)
        return Checkpoint(self.state, **kw)

    def test_steps_sharing_one_output_file_are_all_skipped_on_restart(self):
        # Regression: five steps append to one results.jsonl. Each append changes the hash, so
        # every earlier step looked damaged and all five ran again on restart.
        shared = os.path.join(self.tmp, "results.jsonl")
        first = self.ck(resume_cmd=False)
        for i in range(5):
            self.assertFalse(first.done(f"s{i}"))
            with open(shared, "a") as f:
                f.write(json.dumps({"step": i}) + "\n")
            first.mark(f"s{i}", outputs=[shared])
        for verify in ("full", "size"):
            again = self.ck(resume_cmd=False, verify=verify)
            self.assertEqual([again.done(f"s{i}") for i in range(5)], [True] * 5, verify)

    def test_shared_output_file_that_is_deleted_or_edited_is_still_caught(self):
        shared = os.path.join(self.tmp, "results.jsonl")
        first = self.ck(resume_cmd=False)
        for i in range(3):
            first.done(f"s{i}")
            with open(shared, "a") as f:
                f.write(json.dumps({"step": i}) + "\n")
            first.mark(f"s{i}", outputs=[shared])
        with open(shared, "a") as f:
            f.write("tampered\n")
        again = self.ck(resume_cmd=False)
        self.assertFalse(again.done("s2"))  # the latest step owns the content check
        os.unlink(shared)
        gone = self.ck(resume_cmd=False)
        self.assertEqual([gone.done(f"s{i}") for i in range(3)], [False] * 3)

    def test_marked_step_is_done_in_a_new_process_view(self):
        first = self.ck()
        self.assertFalse(first.done("a"))
        first.mark("a", outputs=[self.out], result={"n": 1})
        second = self.ck()
        self.assertTrue(second.done("a"))
        self.assertEqual(second.result("a"), {"n": 1})
        self.assertEqual(second.summary()["skipped"], 1)

    def test_recorded_seconds_come_from_done_to_mark(self):
        ck = self.ck()
        ck.done("slow")
        time.sleep(0.05)
        ck.mark("slow")
        again = self.ck()
        again.done("slow")
        self.assertGreaterEqual(again.saved_secs, 0.04)

    def test_missing_output_means_redo(self):
        self.ck().mark("a", outputs=[self.out])
        os.remove(self.out)
        ck = self.ck()
        self.assertFalse(ck.done("a"))
        self.assertIn("missing", ck.rejected["a"])

    def test_cut_output_means_redo(self):
        self.ck().mark("a", outputs=[self.out])
        with open(self.out, "r+b") as f:
            f.truncate(100)
        ck = self.ck()
        self.assertFalse(ck.done("a"))
        self.assertIn("size changed", ck.rejected["a"])

    def test_same_size_different_content_means_redo(self):
        self.ck().mark("a", outputs=[self.out])
        data = bytearray(read(self.out))
        data[-20] ^= 0x01
        write(self.out, bytes(data))
        ck = self.ck()
        self.assertFalse(ck.done("a"))
        self.assertIn("content changed", ck.rejected["a"])

    def test_size_mode_uses_format_check(self):
        self.ck().mark("a", outputs=[self.out])
        ck = self.ck(verify="size")
        self.assertTrue(ck.done("a"))

    def test_mark_refuses_a_half_written_output(self):
        with open(self.out, "r+b") as f:
            f.truncate(200)
        ck = self.ck()
        ck.done("a")
        with self.assertRaises(IncompleteOutput):
            ck.mark("a", outputs=[self.out])
        self.assertNotIn("a", read_ledger(self.state)[0])

    def test_changed_inputs_mean_redo(self):
        ck = self.ck()
        ck.done("q1", inputs={"prompt": "v1"})
        ck.mark("q1")
        self.assertTrue(self.ck().done("q1", inputs={"prompt": "v1"}))
        self.assertFalse(self.ck().done("q1", inputs={"prompt": "v2"}))

    def test_torn_last_line_is_ignored(self):
        ck = self.ck()
        ck.mark("a")
        ck.mark("b")
        with open(os.path.join(self.state, "ledger.jsonl"), "a") as f:
            f.write('{"key": "c", "outputs": [], "secs": 1.0, "v"')
        again = self.ck()
        self.assertEqual(again.torn, 1)
        self.assertTrue(again.done("a") and again.done("b"))
        self.assertFalse(again.done("c"))

    def test_step_marked_after_a_torn_line_survives(self):
        # A crash mid-append leaves a fragment with no newline; the next record must not join it.
        self.ck().mark("a")
        with open(os.path.join(self.state, "ledger.jsonl"), "a") as f:
            f.write('{"key": "b", "outputs": [], "se')
        resumed = self.ck()
        resumed.mark("c")
        again = self.ck()
        self.assertEqual(again.torn, 1)
        self.assertTrue(again.done("a"))
        self.assertTrue(again.done("c"))

    def test_resume_script_uses_this_interpreter(self):
        ck = self.ck(resume_cmd=None)
        script = read(ck.resume_path, "r")
        self.assertIn(sys.executable, script)

    def test_edited_line_fails_its_checksum(self):
        self.ck().mark("a", result={"answer": 41})
        path = os.path.join(self.state, "ledger.jsonl")
        text = read(path, "r").replace('"answer":41', '"answer":42')
        write(path, mode="w", data=text)
        again = self.ck()
        self.assertEqual(again.torn, 1)
        self.assertFalse(again.done("a"))

    def test_step_runs_once(self):
        calls = []

        def work(x):
            calls.append(x)
            return x * 2

        self.assertEqual(self.ck().step("double", work, 21), 42)
        self.assertEqual(self.ck().step("double", work, 21), 42)
        self.assertEqual(calls, [21])

    def test_result_must_be_json(self):
        ck = self.ck()
        with self.assertRaises(TypeError):
            ck.mark("bad", result=object())
        self.assertEqual(read_ledger(self.state)[0], {})

    def test_forget(self):
        ck = self.ck()
        ck.mark("a")
        ck.forget("a")
        self.assertFalse(self.ck().done("a"))

    def test_resume_script_is_written_at_start(self):
        self.ck(resume_cmd=["python3", "job.py", "--frames", "40"])
        script = read(os.path.join(self.state, "resume.sh"), "r")
        self.assertIn("exec python3 job.py --frames 40", script)
        self.assertIn("cd ", script)
        self.assertTrue(os.access(os.path.join(self.state, "resume.sh"), os.X_OK))

    def test_full_fsync_mode(self):
        self.ck(fsync="full").mark("a", outputs=[self.out])
        self.assertTrue(self.ck().done("a"))

    def test_parallel_writers_do_not_interleave(self):
        workers = [multiprocessing.Process(target=_mark_many, args=(self.state, w, 50)) for w in range(4)]
        for p in workers:
            p.start()
        for p in workers:
            p.join()
        records, torn = read_ledger(self.state)
        self.assertEqual(torn, 0)
        self.assertEqual(len(records), 200)


class AtomicWriteTests(unittest.TestCase):
    def test_failure_leaves_nothing_behind(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "clip.mp4")
            with self.assertRaises(RuntimeError):
                with atomic_path(target) as part:
                    self.assertTrue(part.endswith(".mp4"))
                    write(part, b"half")
                    raise RuntimeError("renderer crashed")
            self.assertEqual(os.listdir(tmp), [])

    def test_missing_folder_is_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "answers", "0.json")
            write_json(target, [1, 2])
            self.assertEqual(json.loads(read(target, "r")), [1, 2])

    def test_success_moves_into_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "out.json")
            write_json(target, {"ok": True})
            self.assertEqual(json.loads(read(target, "r")), {"ok": True})
            self.assertEqual(os.listdir(tmp), ["out.json"])


class KillNineTests(unittest.TestCase):
    """The real thing: SIGKILL a job mid-run, restart it, count what is redone."""

    JOB = textwrap.dedent("""
        import os, sys, time
        sys.path.insert(0, {root!r})
        from run_checkpoint import Checkpoint
        ck = Checkpoint("state", quiet=True)
        os.makedirs("out", exist_ok=True)
        for i in range(30):
            key, out = f"s{{i}}", f"out/{{i}}.json"
            if ck.done(key):
                continue
            with open(out, "w") as f:      # written in two halves on purpose
                f.write('{{"step": %d, "pad": "' % i)
                f.flush()
                time.sleep(0.02)
                f.write('x"}}')
            ck.mark(key, outputs=[out])
            print(key, flush=True)
    """)

    def test_sigkill_then_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "job.py"), "w") as f:
                f.write(self.JOB.format(root=ROOT))
            proc = subprocess.Popen([sys.executable, "job.py"], cwd=tmp, stdout=subprocess.PIPE, text=True)
            for _ in range(12):
                proc.stdout.readline()
            time.sleep(0.01)  # land inside a step
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait()
            proc.stdout.close()
            before = set(read_ledger(os.path.join(tmp, "state"))[0])
            self.assertGreaterEqual(len(before), 12)
            rerun = subprocess.run([sys.executable, "job.py"], cwd=tmp, capture_output=True, text=True, check=True)
            redone = rerun.stdout.split()
            self.assertEqual(len(redone), 30 - len(before))
            self.assertFalse(before & set(redone))
            for i in range(30):
                json.loads(read(os.path.join(tmp, "out", f"{i}.json"), "r"))


if __name__ == "__main__":
    unittest.main()
