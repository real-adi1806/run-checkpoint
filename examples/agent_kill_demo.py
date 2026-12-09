"""Kill an agent-style job with SIGKILL while a model call is in flight, then resume it.

    python examples/agent_kill_demo.py --steps 8 --kill-after 5

For each mode (none = start over, ckpt = run-checkpoint), in a fresh folder:
  1. start agent_steps.py in its own process group;
  2. once `--kill-after` answers are saved and the next model call has started, wait
     half a second and send SIGKILL to the whole group (the model call dies with it);
  3. run the same command again to the end, timing it and counting model calls;
  4. parse every answer file to count broken ones.
Every model call this script causes is counted in the output, including the ones killed
in flight. Results go to examples/results/agent-kill-demo.json (no machine paths in it).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import signal
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(HERE, "agent_steps.py")
sys.path.insert(0, HERE)

from agent_steps import DEFAULT_CMD  # noqa: E402


def calls_started(cwd: str) -> int:
    try:
        with open(os.path.join(cwd, "calls.log")) as f:
            return sum(1 for line in f if " start " in line)
    except FileNotFoundError:
        return 0


def costs(stdout: str) -> float:
    total = 0.0
    for line in stdout.splitlines():
        value = line.rsplit("cost ", 1)[-1] if line.startswith("answered ") else "None"
        total += float(value) if value != "None" else 0.0
    return total


def broken_answers(cwd: str, steps: int) -> int:
    bad = 0
    for i in range(steps):
        try:
            with open(os.path.join(cwd, "answers", f"step-{i:02d}.json")) as f:
                bad += not json.load(f).get("reply")
        except (OSError, ValueError):
            bad += 1
    return bad


def trial(mode: str, args) -> dict:
    cmd = [sys.executable, AGENT, "--steps", str(args.steps), "--mode", mode, "--model-cmd", args.model_cmd]
    with tempfile.TemporaryDirectory() as cwd:
        t0 = time.monotonic()
        proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, start_new_session=True)
        answered, first_out = 0, []
        while answered < args.kill_after:
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError("job ended before the kill point")
            first_out.append(line)
            answered += line.startswith("answered ")
        while calls_started(cwd) <= answered:
            time.sleep(0.01)
        time.sleep(0.5)  # the next model call is now in flight
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        proc.stdout.close()
        before_kill = {"secs": round(time.monotonic() - t0, 2), "answers_saved": answered,
                       "calls_started": calls_started(cwd), "cost_usd": round(costs("".join(first_out)), 6)}
        t1 = time.monotonic()
        rerun = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=True)
        resume = {"secs": round(time.monotonic() - t1, 2),
                  "calls_started": calls_started(cwd) - before_kill["calls_started"],
                  "cost_usd": round(costs(rerun.stdout), 6),
                  "broken_answers_after": broken_answers(cwd, args.steps)}
    return {"before_kill": before_kill, "resume": resume}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--steps", type=int, default=8)
    p.add_argument("--kill-after", type=int, default=5)
    p.add_argument("--model-cmd", default=DEFAULT_CMD)
    p.add_argument("--out", default=os.path.join(HERE, "results", "agent-kill-demo.json"))
    args = p.parse_args()
    results = {m: trial(m, args) for m in ("none", "ckpt")}
    for m, r in results.items():
        print(f"{m:<5} killed after {r['before_kill']['answers_saved']} answers; resume made "
              f"{r['resume']['calls_started']} model calls in {r['resume']['secs']:.2f} s "
              f"(${r['resume']['cost_usd']:.5f}), broken answers after: {r['resume']['broken_answers_after']}")
    total_calls = sum(r["before_kill"]["calls_started"] + r["resume"]["calls_started"] for r in results.values())
    model = "haiku via claude -p" if args.model_cmd == DEFAULT_CMD else "custom --model-cmd"
    out = {"when": time.strftime("%Y-%m-%d %H:%M"), "python": platform.python_version(),
           "system": platform.system(), "model": model, "steps": args.steps,
           "kill_after": args.kill_after, "total_model_calls_started": total_calls, "results": results}
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w") as f:
        json.dump(out, f, indent=2)
    print(f"{total_calls} model calls started in total; wrote {os.path.relpath(args.out)}")


if __name__ == "__main__":
    main()
