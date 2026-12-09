"""What run-checkpoint costs when nothing goes wrong: time per mark() and time to verify on restart.

    python bench/overhead.py [--steps 200] [--kb 512]

Each step writes one output of --kb kilobytes of random bytes (written outside the timer),
then mark() is timed with fsync off, on (default) and "full" (F_FULLFSYNC on macOS).
Then a fresh Checkpoint checks all steps with done(): verify="full" (re-hash every output)
and verify="size". Writes bench/results/overhead.json.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from run_checkpoint import Checkpoint  # noqa: E402


def mark_times(folder: str, steps: int, size: int, fsync) -> list:
    ck = Checkpoint(os.path.join(folder, "state"), fsync=fsync, quiet=True, resume_cmd=False)
    times = []
    for i in range(steps):
        out = os.path.join(folder, f"out-{i:04d}.bin")
        with open(out, "wb") as f:
            f.write(os.urandom(size))
        t0 = time.perf_counter()
        ck.mark(f"s{i}", outputs=[out])
        times.append(time.perf_counter() - t0)
    return times


def verify_secs(folder: str, steps: int, verify: str) -> float:
    t0 = time.perf_counter()
    ck = Checkpoint(os.path.join(folder, "state"), verify=verify, quiet=True, resume_cmd=False)
    assert all(ck.done(f"s{i}") for i in range(steps))
    return time.perf_counter() - t0


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--steps", type=int, default=200)
    p.add_argument("--kb", type=int, default=512)
    args = p.parse_args()
    size = args.kb * 1024
    result = {"when": time.strftime("%Y-%m-%d %H:%M"), "python": platform.python_version(),
              "system": platform.system(), "machine": platform.machine(),
              "steps": args.steps, "output_kb": args.kb, "mark_ms": {}, "restart_verify_secs": {}}
    for label, fsync in (("fsync off", False), ("fsync on", True), ("fsync full", "full")):
        with tempfile.TemporaryDirectory() as folder:
            times = mark_times(folder, args.steps, size, fsync)
            result["mark_ms"][label] = {"median": round(statistics.median(times) * 1000, 2),
                                        "p95": round(sorted(times)[int(0.95 * len(times))] * 1000, 2)}
            if fsync is True:
                for verify in ("full", "size"):
                    result["restart_verify_secs"][verify] = round(verify_secs(folder, args.steps, verify), 3)
    for label, ms in result["mark_ms"].items():
        print(f"mark() with {label:<10}: median {ms['median']:.2f} ms, p95 {ms['p95']:.2f} ms")
    for verify, secs in result["restart_verify_secs"].items():
        print(f"restart check of {args.steps} steps x {args.kb} KB, verify={verify}: {secs:.3f} s")
    out = os.path.join(HERE, "results", "overhead.json")
    with open(out, "w") as f:
        json.dump(result, f, indent=2)
    print(f"wrote {os.path.relpath(out, os.path.dirname(HERE))}")


if __name__ == "__main__":
    main()
