import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENT = os.path.join(ROOT, "examples", "agent_steps.py")
# Stands in for a model: answers instantly, reports a cost like `claude -p --output-format json` does.
FAKE_MODEL = (f"{sys.executable} -c \"import sys, json; "
              "print(json.dumps({'result': 'answer to ' + sys.argv[1][:20], 'total_cost_usd': 0.001}))\"")


class AgentExampleTests(unittest.TestCase):
    def run_agent(self, cwd, mode="ckpt", steps=4):
        return subprocess.run([sys.executable, AGENT, "--steps", str(steps), "--mode", mode,
                               "--model-cmd", FAKE_MODEL], cwd=cwd, capture_output=True, text=True, check=True)

    def calls(self, cwd):
        with open(os.path.join(cwd, "calls.log")) as f:
            return sum(1 for _ in f)

    def test_second_run_makes_no_model_calls(self):
        with tempfile.TemporaryDirectory() as cwd:
            self.run_agent(cwd)
            self.assertEqual(self.calls(cwd), 4)
            self.run_agent(cwd)
            self.assertEqual(self.calls(cwd), 4)
            with open(os.path.join(cwd, "answers", "step-03.json")) as f:
                self.assertTrue(json.load(f)["reply"].startswith("answer to"))

    def test_lost_answer_is_asked_again(self):
        with tempfile.TemporaryDirectory() as cwd:
            self.run_agent(cwd)
            with open(os.path.join(cwd, "answers", "step-01.json"), "r+b") as f:
                f.truncate(30)
            self.run_agent(cwd)
            self.assertEqual(self.calls(cwd), 5)

    def test_none_mode_starts_over(self):
        with tempfile.TemporaryDirectory() as cwd:
            self.run_agent(cwd, mode="none")
            self.run_agent(cwd, mode="none")
            self.assertEqual(self.calls(cwd), 8)


if __name__ == "__main__":
    unittest.main()
