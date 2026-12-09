"""Same render job, same kill, many ways to resume: make, doit (3 backends), Snakemake, DVC,
joblib.Memory, Prefect task caching, redun File outputs, skip-if-exists, run-checkpoint (library) and
run-checkpoint (CLI in a shell loop).

    python bench/compare_tools.py              # all tools
    python bench/compare_tools.py prefect      # only tools whose label contains "prefect"

Needs make on PATH and: pip install doit joblib snakemake dvc prefect redun (in one venv).

Test 1 (kill): start the job, wait until KILL_AFTER frames finished and the next frame's file
has bytes, send a signal to the whole process group, rerun to the end. SIGKILL for every
tool, plus SIGTERM for make, because make cleans up after SIGTERM but cannot after SIGKILL.
Test 2 (damage): after a clean full run, cut frame 5 in half and delete frame 9, rerun.
Each final frame is decoded with zlib (independent of run-checkpoint) to count broken ones.
Writes bench/results/compare-tools.json with no machine paths.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "examples"))

from kill_and_resume import png_decodes  # noqa: E402

FRAMES, KILL_AFTER, W, H, ITERS = 40, 24, 160, 120, 400
PY = sys.executable

RENDER_ONE = f'''import sys
sys.path.insert(0, {os.path.join(ROOT, "examples")!r}); sys.path.insert(0, {ROOT!r})
from render_frames import render_png
i, out = int(sys.argv[1]), sys.argv[2]
render_png(out, i, {W}, {H}, {ITERS})
print("rendered", out, flush=True)
'''

MAKEFILE = f'''FRAMES := $(shell seq -f 'frames/frame-%03g.png' 0 {FRAMES - 1})
all: $(FRAMES)
frames/frame-%.png:
\t@mkdir -p frames
\t@{PY} render_one.py $$(echo $* | sed 's/^0*\\([0-9]\\)/\\1/') $@
'''

DODO = f'''import os, sys
sys.path.insert(0, {os.path.join(ROOT, "examples")!r}); sys.path.insert(0, {ROOT!r})
from render_frames import render_png
DOIT_CONFIG = {{"verbosity": 2}}
def render(i, out):
    os.makedirs("frames", exist_ok=True)
    render_png(out, i, {W}, {H}, {ITERS})
    print("rendered", out, flush=True)
def task_frame():
    for i in range({FRAMES}):
        out = f"frames/frame-{{i:03d}}.png"
        yield {{"name": str(i), "actions": [(render, [i, out])], "targets": [out],
               "file_dep": ["render_one.py"]}}
'''

JOBLIB = f'''import os, sys
sys.path.insert(0, {os.path.join(ROOT, "examples")!r}); sys.path.insert(0, {ROOT!r})
from joblib import Memory
from render_frames import render_png
mem = Memory(".joblib", verbose=0)
@mem.cache
def render(i, out):
    render_png(out, i, {W}, {H}, {ITERS})
    print("rendered", out, flush=True)
os.makedirs("frames", exist_ok=True)
for i in range({FRAMES}):
    render(i, f"frames/frame-{{i:03d}}.png")
'''

PREFECT = f'''import os, sys
sys.path.insert(0, {os.path.join(ROOT, "examples")!r}); sys.path.insert(0, {ROOT!r})
os.environ.update(PREFECT_HOME=os.path.abspath(".prefect"), PREFECT_LOGGING_LEVEL="ERROR",
                  PREFECT_SERVER_ANALYTICS_ENABLED="false")
from prefect import flow, task
from prefect.cache_policies import INPUTS
from render_frames import render_png
@task(cache_policy=INPUTS, persist_result=True)
def render(i, out):
    render_png(out, i, {W}, {H}, {ITERS})
    print("rendered", out, flush=True)
    return out
@flow
def job():
    os.makedirs("frames", exist_ok=True)
    for i in range({FRAMES}):
        render(i, f"frames/frame-{{i:03d}}.png")
if __name__ == "__main__":
    job()
'''

REDUN = f'''import os, sys
sys.path.insert(0, {os.path.join(ROOT, "examples")!r}); sys.path.insert(0, {ROOT!r})
from redun import task, File, Scheduler
from redun.config import Config
from render_frames import render_png
redun_namespace = "bench"
@task()
def render(i: int, out: str) -> File:
    os.makedirs("frames", exist_ok=True)
    render_png(out, i, {W}, {H}, {ITERS})
    print("rendered", out, flush=True)
    return File(out)
@task()
def job():
    return [render(i, f"frames/frame-{{i:03d}}.png") for i in range({FRAMES})]
if __name__ == "__main__":
    cfg = Config({{"backend": {{"db_uri": "sqlite:///redun.db"}},
                  "executors.default": {{"type": "local", "max_workers": 1}}}})
    s = Scheduler(config=cfg)
    s.load()
    s.run(job())
'''

EXISTS = f'''import os, sys
sys.path.insert(0, {os.path.join(ROOT, "examples")!r}); sys.path.insert(0, {ROOT!r})
from render_frames import render_png
os.makedirs("frames", exist_ok=True)
for i in range({FRAMES}):
    out = f"frames/frame-{{i:03d}}.png"
    if os.path.exists(out):
        continue
    render_png(out, i, {W}, {H}, {ITERS})
    print("rendered", out, flush=True)
'''

LIBRARY = f'''import os, sys
sys.path.insert(0, {os.path.join(ROOT, "examples")!r}); sys.path.insert(0, {ROOT!r})
from render_frames import render_png
from run_checkpoint import Checkpoint
ck = Checkpoint(".checkpoints/render", quiet=True)
os.makedirs("frames", exist_ok=True)
for i in range({FRAMES}):
    key, out = f"frame-{{i:03d}}", f"frames/frame-{{i:03d}}.png"
    if ck.done(key):
        continue
    render_png(out, i, {W}, {H}, {ITERS})
    ck.mark(key, outputs=[out])
    print("rendered", out, flush=True)
'''

SHELL = f'''#!/bin/sh
mkdir -p frames
for i in $(seq 0 {FRAMES - 1}); do
  f=$(printf 'frames/frame-%03d.png' "$i")
  PYTHONPATH={ROOT!r} {PY} -m run_checkpoint run .checkpoints/render "frame-$i" --out "$f" -- {PY} render_one.py "$i" "$f" || exit 1
done
'''

SNAKEFILE = f'''rule all:
    input: [f"frames/frame-{{i:03d}}.png" for i in range({FRAMES})]
rule frame:
    output: "frames/frame-{{n}}.png"
    shell: "{PY} render_one.py {{wildcards.n}} {{output}}"
'''

DVC_YAML = "stages:\n  frame:\n    foreach: [" + ", ".join(f"'{i:03d}'" for i in range(FRAMES)) + f"""]
    do:
      cmd: {PY} render_one.py ${{item}} frames/frame-${{item}}.png
      deps:
        - render_one.py
      outs:
        - frames/frame-${{item}}.png
"""

DVC_SH = f'''#!/bin/sh
export DVC_NO_ANALYTICS=1
[ -d .dvc ] || {os.path.join(os.path.dirname(PY), "dvc")} init --no-scm -q
mkdir -p frames
exec {os.path.join(os.path.dirname(PY), "dvc")} repro
'''

SNAKEMAKE = [os.path.join(os.path.dirname(PY), "snakemake"), "-c1", "--quiet", "all", "--rerun-incomplete"]
UNLOCK = {"snakemake --rerun-incomplete": [SNAKEMAKE[0], "--unlock", "all"]}

TOOLS = {
    "make (SIGTERM)": ("Makefile", MAKEFILE, ["make", "-s"], signal.SIGTERM),
    "make (SIGKILL)": ("Makefile", MAKEFILE, ["make", "-s"], signal.SIGKILL),
    "doit": ("dodo.py", DODO, [PY, "-m", "doit", "-f", "dodo.py"], signal.SIGKILL),
    "doit --backend sqlite3": ("dodo.py", DODO, [PY, "-m", "doit", "-f", "dodo.py", "--backend", "sqlite3"],
                               signal.SIGKILL),
    "doit --backend json": ("dodo.py", DODO, [PY, "-m", "doit", "-f", "dodo.py", "--backend", "json"],
                            signal.SIGKILL),
    "snakemake --rerun-incomplete": ("Snakefile", SNAKEFILE, SNAKEMAKE, signal.SIGKILL),
    "dvc repro": ("dvc.yaml", DVC_YAML, ["sh", "-c", DVC_SH], signal.SIGKILL),
    "joblib.Memory": ("job.py", JOBLIB, [PY, "job.py"], signal.SIGKILL),
    "prefect task cache (INPUTS)": ("job.py", PREFECT, [PY, "job.py"], signal.SIGKILL),
    "redun (File outputs)": ("job.py", REDUN, [PY, "job.py"], signal.SIGKILL),
    "skip if file exists": ("job.py", EXISTS, [PY, "job.py"], signal.SIGKILL),
    "run-checkpoint (library)": ("job.py", LIBRARY, [PY, "job.py"], signal.SIGKILL),
    "run-checkpoint (CLI loop)": ("job.sh", SHELL, ["sh", "job.sh"], signal.SIGKILL),
}


def setup(cwd: str, name: str, text: str) -> None:
    with open(os.path.join(cwd, name), "w") as f:
        f.write(text)
    with open(os.path.join(cwd, "render_one.py"), "w") as f:
        f.write(RENDER_ONE)


def run_to_end(cmd, cwd) -> dict:
    t0 = time.monotonic()
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    return {"secs": round(time.monotonic() - t0, 2), "rendered": proc.stdout.count("rendered "),
            "exit": proc.returncode}


def run_and_kill(cmd, cwd, sig) -> int:
    """Wait for KILL_AFTER finished frames, then kill while some frame is half-written.

    Frames are matched by name, not position, because Snakemake runs jobs in any order.
    """
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, start_new_session=True)
    finished = set()
    while len(finished) < KILL_AFTER:
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError(f"{cmd} ended early")
        if "rendered " in line:
            finished.add(os.path.basename(line.split("rendered ", 1)[1].split()[0]))
    frames = os.path.join(cwd, "frames")
    while True:
        partial = [n for n in os.listdir(frames) if n.endswith(".png") and n not in finished
                   and os.path.getsize(os.path.join(frames, n)) > 0
                   and not png_decodes(os.path.join(frames, n), W, H)]
        if partial:
            break
        time.sleep(0.001)
    os.killpg(proc.pid, sig)
    proc.wait()
    time.sleep(0.3)  # let make finish its own cleanup after SIGTERM
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    return len(finished)


def broken(cwd) -> int:
    return sum(not png_decodes(os.path.join(cwd, "frames", f"frame-{i:03d}.png"), W, H)
               for i in range(FRAMES))


def main() -> None:
    results = {}
    wanted = sys.argv[1:]
    for tool, (name, text, cmd, sig) in TOOLS.items():
        if wanted and not any(w in tool for w in wanted):
            continue
        with tempfile.TemporaryDirectory() as cwd:
            setup(cwd, name, text)
            done = run_and_kill(cmd, cwd, sig)
            again = run_to_end(cmd, cwd)
            kill = {"signal": sig.name, "finished_before_kill": done, "first_rerun_exit": again["exit"]}
            if again["exit"] != 0 and tool in UNLOCK:  # what its error message tells you to do
                subprocess.run(UNLOCK[tool], cwd=cwd, capture_output=True)
                kill["manual_step"] = " ".join(["snakemake"] + UNLOCK[tool][1:])
                again = run_to_end(cmd, cwd)
            kill.update({"rendered_on_rerun": again["rendered"], "rerun_secs": again["secs"],
                         "rerun_exit": again["exit"], "broken_after": broken(cwd)})
        with tempfile.TemporaryDirectory() as cwd:
            setup(cwd, name, text)
            first = run_to_end(cmd, cwd)
            cut = os.path.join(cwd, "frames", "frame-005.png")
            with open(cut, "r+b") as f:
                f.truncate(os.path.getsize(cut) // 2)
            os.remove(os.path.join(cwd, "frames", "frame-009.png"))
            again = run_to_end(cmd, cwd)
            damage = {"full_run_secs": first["secs"], "rendered_on_rerun": again["rendered"],
                      "rerun_secs": again["secs"], "broken_after": broken(cwd)}
        results[tool] = {"kill": kill, "damage": damage}
        print(f"{tool:<29} kill: redid {kill['rendered_on_rerun']:>2} frames in {kill['rerun_secs']:5.2f} s, "
              f"broken after {kill['broken_after']} | damage: redid {damage['rendered_on_rerun']:>2}, "
              f"broken after {damage['broken_after']}", flush=True)
    versions = {"python": platform.python_version(), "make": subprocess.run(
        ["make", "--version"], capture_output=True, text=True).stdout.splitlines()[0]}
    for mod in ("doit", "joblib", "snakemake", "dvc", "prefect", "redun"):
        try:
            m = __import__(mod)
            versions[mod] = ".".join(map(str, m.__version__)) if isinstance(m.__version__, tuple) else m.__version__
        except ImportError:
            versions[mod] = None
    out = os.path.join(HERE, "results", "compare-tools.json" if not wanted else "compare-tools-subset.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w") as f:
        json.dump({"when": time.strftime("%Y-%m-%d %H:%M"), "frames": FRAMES, "kill_after": KILL_AFTER,
                   "versions": versions, "results": results}, f, indent=2)
    print(f"wrote {os.path.relpath(out, ROOT)}")


if __name__ == "__main__":
    if not shutil.which("make"):
        sys.exit("make not found")
    main()
