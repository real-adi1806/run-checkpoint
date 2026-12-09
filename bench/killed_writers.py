"""Real half-written files: start ffmpeg writing a file, SIGKILL it mid-write, run check_file.

    python bench/killed_writers.py          # needs ffmpeg on PATH; about a minute

For each format, two runs of the same ffmpeg command in a fresh folder:
  killed:   SIGKILL after a short delay, only counted if ffmpeg was still running at that moment
            (so the writer certainly did not finish) and the file has bytes in it;
  finished: the same command with a shorter input, left to exit 0 (the file is whole).
A good checker says BAD for every killed file and ok for every finished one.
clip-flushed.mkv is a known miss, kept on purpose: with -flush_packets 1 ffmpeg writes each
Matroska Cluster out whole, so a kill between two Clusters leaves a file of unknown size that is
whole up to its last byte, and nothing in it says more should follow.
Writes bench/results/killed-writers.json.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from run_checkpoint import check_file  # noqa: E402

VIDEO = ["-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30"]
AUDIO = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"]
X264 = ["-c:v", "libx264", "-preset", "veryslow", "-pix_fmt", "yuv420p"]
X264_FAST = ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
VP9 = ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-b:v", "2M"]
# name, input, encoder args, seconds of input when killed, seconds when left to finish, kill delay
CASES = [
    ("clip.mp4", VIDEO, X264, 60, 1, 2.0),
    ("clip-faststart.mp4", VIDEO, X264 + ["-movflags", "+faststart"], 60, 1, 2.0),
    ("clip.mov", VIDEO, ["-c:v", "mpeg4", "-q:v", "2"], 600, 1, 1.0),
    ("clip.m4a", AUDIO, ["-c:a", "aac"], 36000, 2, 1.0),
    ("anim.gif", VIDEO, ["-c:v", "gif"], 60, 1, 1.5),
    ("tone.wav", AUDIO, ["-c:a", "pcm_s16le"], 36000, 2, 0.3),
    ("clip.mkv", VIDEO, X264, 60, 1, 5.0),
    ("clip.webm", VIDEO, VP9, 600, 1, 2.0),
    ("clip-flushed.mkv", VIDEO, X264_FAST + ["-flush_packets", "1"], 600, 1, 2.0),
]


def ffmpeg(out: str, source: list, codec: list, secs: float) -> list:
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *source, "-t", str(secs), *codec, out]


def killed(cwd: str, name: str, source: list, codec: list, secs: float, delay: float) -> dict:
    out = os.path.join(cwd, "killed-" + name)
    proc = subprocess.Popen(ffmpeg(out, source, codec, secs), stdin=subprocess.DEVNULL)
    time.sleep(delay)
    running = proc.poll() is None
    proc.send_signal(signal.SIGKILL)
    proc.wait()
    size = os.path.getsize(out) if os.path.exists(out) else 0
    verdict = check_file(out)
    return {"writer_still_running_at_kill": running, "bytes": size,
            "flagged": not verdict.ok, "reason": verdict.reason}


def finished(cwd: str, name: str, source: list, codec: list, secs: float) -> dict:
    out = os.path.join(cwd, "whole-" + name)
    code = subprocess.run(ffmpeg(out, source, codec, secs), stdin=subprocess.DEVNULL).returncode
    verdict = check_file(out)
    return {"ffmpeg_exit": code, "bytes": os.path.getsize(out), "flagged": not verdict.ok,
            "reason": verdict.reason}


def main() -> None:
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg not found")
    version = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True).stdout.split("\n")[0]
    rows = {}
    with tempfile.TemporaryDirectory() as cwd:
        for name, source, codec, long_secs, short_secs, delay in CASES:
            rows[name] = {"killed": killed(cwd, name, source, codec, long_secs, delay),
                          "finished": finished(cwd, name, source, codec, short_secs)}
            k, f = rows[name]["killed"], rows[name]["finished"]
            print(f"{name:<20} killed mid-write: {'BAD' if k['flagged'] else 'ok '} ({k['bytes']} bytes, "
                  f"writer running: {k['writer_still_running_at_kill']})  "
                  f"finished: {'BAD' if f['flagged'] else 'ok '}  {k['reason'] if k['flagged'] else ''}")
    valid = {n: r for n, r in rows.items() if r["killed"]["writer_still_running_at_kill"] and r["killed"]["bytes"]}
    summary = {"when": time.strftime("%Y-%m-%d %H:%M"), "ffmpeg": version,
               "killed_files": len(valid), "killed_files_flagged": sum(r["killed"]["flagged"] for r in valid.values()),
               "finished_files": len(rows), "finished_files_flagged": sum(r["finished"]["flagged"] for r in rows.values()),
               "rows": rows}
    out = os.path.join(HERE, "results", "killed-writers.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w") as fh:
        json.dump(summary, fh, indent=2)
    print(f"\nkilled mid-write: {summary['killed_files_flagged']} of {summary['killed_files']} flagged; "
          f"finished: {summary['finished_files_flagged']} of {summary['finished_files']} flagged; "
          f"wrote {os.path.relpath(out, os.path.dirname(HERE))}")


if __name__ == "__main__":
    main()
