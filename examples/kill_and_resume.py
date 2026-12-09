"""Kill a render job with SIGKILL mid-frame, resume it, and measure what each approach costs.

    python examples/kill_and_resume.py --frames 40 --kill-after 24 --trials 3

For each mode (none = start over, exists = skip if the file exists, ckpt = run-checkpoint)
and each trial, in a fresh folder:
  1. start render_frames.py in its own process group;
  2. once `--kill-after` frames have finished AND the next frame's file has bytes in it,
     send SIGKILL to the whole group (no cleanup code can run, like a power cut to the process);
  3. run the same command again to the end and time it;
  4. decode every final PNG with zlib (independent of run-checkpoint's own checks) and count
     frames that are broken.
Then a second test: after a clean full run, cut one finished frame in half and delete another,
rerun, and count what each mode redoes and what is left broken.
Results go to examples/results/kill-and-resume.json (no machine paths in it).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import signal
import statistics
import struct
import subprocess
import sys
import tempfile
import time
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
RENDER = os.path.join(HERE, "render_frames.py")
MODES = ("none", "exists", "ckpt")


def png_decodes(path: str, width: int, height: int) -> bool:
    """Independent check: every IDAT inflates to exactly height * (1 + 3 * width) bytes."""
    try:
        data = open(path, "rb").read()
    except OSError:
        return False
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    pos, idat, seen_end = 8, b"", False
    while pos + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        if pos + 12 + length > len(data):
            return False
        if kind == b"IDAT":
            idat += data[pos + 8:pos + 8 + length]
        if kind == b"IEND":
            seen_end = True
            break
        pos += 12 + length
    try:
        raw = zlib.decompress(idat)
    except zlib.error:
        return False
    return seen_end and len(raw) == height * (1 + 3 * width)


def command(mode: str, frames: int, size: str) -> list:
    return [sys.executable, RENDER, "--frames", str(frames), "--size", size, "--mode", mode]


def run_to_end(cmd: list, cwd: str) -> dict:
    t0 = time.monotonic()
    out = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=True).stdout
    return {"secs": round(time.monotonic() - t0, 3), "rendered": out.count("rendered ")}


def run_and_kill(cmd: list, cwd: str, kill_after: int) -> dict:
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, start_new_session=True)
    t0 = time.monotonic()
    done = 0
    while done < kill_after:
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("job ended before the kill point")
        done += line.startswith("rendered ")
    nxt = os.path.join(cwd, "frames", f"frame-{done:03d}.png")
    while not (os.path.exists(nxt) and os.path.getsize(nxt) > 0):
        time.sleep(0.001)
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
    return {"secs_before_kill": round(time.monotonic() - t0, 3), "finished_before_kill": done,
            "partial_frame_bytes": os.path.getsize(nxt)}


def broken_frames(cwd: str, frames: int, width: int, height: int) -> int:
    return sum(not png_decodes(os.path.join(cwd, "frames", f"frame-{i:03d}.png"), width, height)
               for i in range(frames))


def kill_trial(mode: str, args, width: int, height: int) -> dict:
    with tempfile.TemporaryDirectory() as cwd:
        cmd = command(mode, args.frames, args.size)
        killed = run_and_kill(cmd, cwd, args.kill_after)
        resumed = run_to_end(cmd, cwd)
        return {**killed, "resume_secs": resumed["secs"], "rendered_on_resume": resumed["rendered"],
                "broken_after_resume": broken_frames(cwd, args.frames, width, height)}


def damage_trial(mode: str, args, width: int, height: int) -> dict:
    with tempfile.TemporaryDirectory() as cwd:
        cmd = command(mode, args.frames, args.size)
        run_to_end(cmd, cwd)
        cut = os.path.join(cwd, "frames", "frame-005.png")
        with open(cut, "r+b") as f:
            f.truncate(os.path.getsize(cut) // 2)
        os.remove(os.path.join(cwd, "frames", "frame-009.png"))
        rerun = run_to_end(cmd, cwd)
        return {"rendered_on_rerun": rerun["rendered"], "rerun_secs": rerun["secs"],
                "broken_after_rerun": broken_frames(cwd, args.frames, width, height)}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--frames", type=int, default=40)
    p.add_argument("--kill-after", type=int, default=24)
    p.add_argument("--size", default="160x120")
    p.add_argument("--trials", type=int, default=3)
    p.add_argument("--out", default=os.path.join(HERE, "results", "kill-and-resume.json"))
    args = p.parse_args()
    width, height = (int(v) for v in args.size.split("x"))

    with tempfile.TemporaryDirectory() as cwd:
        full = run_to_end(command("none", args.frames, args.size), cwd)
    print(f"uninterrupted run of {args.frames} frames: {full['secs']:.2f} s")

    kill = {m: [kill_trial(m, args, width, height) for _ in range(args.trials)] for m in MODES}
    damage = {m: damage_trial(m, args, width, height) for m in MODES}

    summary = {}
    for m in MODES:
        rows = kill[m]
        summary[m] = {
            "median_resume_secs": round(statistics.median(r["resume_secs"] for r in rows), 3),
            "rendered_on_resume": [r["rendered_on_resume"] for r in rows],
            "broken_after_resume": [r["broken_after_resume"] for r in rows],
            "damage_test": damage[m],
        }
        print(f"{m:<7} resume {summary[m]['median_resume_secs']:6.2f} s (median of {args.trials}), "
              f"rendered on resume {summary[m]['rendered_on_resume']}, "
              f"broken frames after {summary[m]['broken_after_resume']}; damage test: "
              f"rerendered {damage[m]['rendered_on_rerun']}, broken after {damage[m]['broken_after_rerun']}")
    saved = summary["none"]["median_resume_secs"] - summary["ckpt"]["median_resume_secs"]
    print(f"run-checkpoint resume saved {saved:.2f} s against starting over "
          f"({args.kill_after} of {args.frames} frames skipped after checks)")
    result = {"when": time.strftime("%Y-%m-%d %H:%M"), "python": platform.python_version(),
              "machine": platform.machine(), "system": platform.system(),
              "frames": args.frames, "kill_after": args.kill_after, "size": args.size,
              "trials": args.trials, "uninterrupted_secs": full["secs"],
              "summary": summary, "kill_trials": kill, "saved_secs_vs_start_over": round(saved, 3)}
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w") as f:
        json.dump(result, f, indent=2)
    print(f"wrote {os.path.relpath(args.out)}")


if __name__ == "__main__":
    main()
