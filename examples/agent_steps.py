"""An agent-style job: one model call per step, one answer file per step.

    python examples/agent_steps.py --steps 8 --mode ckpt   # with run-checkpoint
    python examples/agent_steps.py --steps 8 --mode none   # start over every time

Each step sends one prompt to a model command and saves the reply to
answers/step-NN.json. With --mode ckpt a restart skips every step whose answer
is on record and still checks out, and asks the model only for the rest.

The default command is Claude Code's CLI on Haiku. --model-cmd takes any command
that accepts the prompt as its last argument and prints the reply, so a local
model or a fake (as in the tests) works the same way.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from run_checkpoint import Checkpoint, write_json  # noqa: E402

DEFAULT_CMD = ("claude -p --model haiku --setting-sources '' --strict-mcp-config --tools '' "
               "--no-session-persistence --output-format json")

TOPICS = ("photosynthesis", "a lighthouse", "tides", "a vaccine", "rainbows", "a compass",
          "volcanoes", "a heartbeat", "echoes", "snowflakes", "magnets", "bread rising")


def prompt_for(i: int) -> str:
    return (f"In one sentence of under 20 words, explain {TOPICS[i % len(TOPICS)]} "
            "to a ten year old. Reply with the sentence only.")


def ask(cmd: str, prompt: str) -> dict:
    """Run the model command once; return the reply text and its cost if the command reports one."""
    proc = subprocess.run(shlex.split(cmd) + [prompt], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(f"model command failed ({proc.returncode}): {proc.stderr.strip()[:200]}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {"reply": proc.stdout.strip(), "cost_usd": None}
    if isinstance(data, dict) and "result" in data:
        if data.get("is_error"):
            raise RuntimeError(f"model returned an error: {str(data.get('result'))[:200]}")
        return {"reply": data["result"], "cost_usd": data.get("total_cost_usd")}
    return {"reply": data, "cost_usd": None}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--steps", type=int, default=8)
    p.add_argument("--mode", choices=("ckpt", "none"), default="ckpt")
    p.add_argument("--model-cmd", default=DEFAULT_CMD)
    p.add_argument("--out", default="answers")
    p.add_argument("--state", default=".checkpoints/agent")
    p.add_argument("--call-log", default="calls.log", help="one line per model call started")
    args = p.parse_args()
    os.makedirs(args.out, exist_ok=True)
    ck = Checkpoint(args.state) if args.mode == "ckpt" else None
    for i in range(args.steps):
        key = f"step-{i:02d}"
        out = os.path.join(args.out, f"{key}.json")
        prompt = prompt_for(i)
        if ck is not None and ck.done(key, inputs={"prompt": prompt, "cmd": args.model_cmd}):
            continue
        with open(args.call_log, "a") as log:
            log.write(f"{time.time():.3f} start {key}\n")
        t0 = time.monotonic()
        answer = ask(args.model_cmd, prompt)
        write_json(out, {"step": i, "prompt": prompt, **answer})
        if ck is not None:
            ck.mark(key, outputs=[out])
        print(f"answered {key} in {time.monotonic() - t0:.2f} s cost {answer['cost_usd']}", flush=True)


if __name__ == "__main__":
    main()
