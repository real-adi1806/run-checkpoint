# run-checkpoint

Resume a long multi-step job after a crash. Steps that finished and whose output files still
check out are skipped; everything else runs again, including a step whose output was left half written.

A 40-frame render killed with `kill -9` after frame 24 resumed in 4.5 s instead of 11.1 s and left
no broken frame behind (median of 3 runs, [`examples/results/kill-and-resume.json`](examples/results/kill-and-resume.json)).

[![tests](https://github.com/real-adi1806/run-checkpoint/actions/workflows/tests.yml/badge.svg)](https://github.com/real-adi1806/run-checkpoint/actions/workflows/tests.yml) ![licence MIT](https://img.shields.io/badge/licence-MIT-blue)

## Install

```sh
pip install git+https://github.com/real-adi1806/run-checkpoint
```

Needs Python 3.9 or newer and nothing else (standard library only). Tested on macOS; the CI
workflow runs the tests on Ubuntu and macOS. The shell resume script needs a POSIX shell.
Windows is untested and probably does not work yet: several processes appending to one ledger
rely on POSIX append writes, and `atomic_path` calls fsync on a read-only file descriptor, which
Windows is documented to refuse.

## Demo: a real `kill -9`

The demo scripts are not in the pip package, so clone the repo first:

```sh
git clone https://github.com/real-adi1806/run-checkpoint
cd run-checkpoint
```

To try it, start the render and, while it runs, enter `pkill -9 -f render_frames.py` in a second
terminal. The frame that gets cut depends on when you kill it, so check `frames/*.png`.

Captured from a real run (paths shortened). The job is killed while frame 7 is being written:

```
$ python examples/render_frames.py --frames 12 --size 320x240
run-checkpoint: 0 step(s) on record; if this run dies, resume with: sh .checkpoints/render/resume.sh
rendered frame-000 in 0.39 s
...
rendered frame-006 in 0.89 s
Killed: 9
$ run-checkpoint check frames/frame-00[5-7].png
ok   png     frames/frame-005.png
ok   png     frames/frame-006.png
BAD  png     frames/frame-007.png  PNG ends before the IEND chunk (cut short)
$ sh .checkpoints/render/resume.sh
run-checkpoint: 7 step(s) on record; if this run dies, resume with: sh .checkpoints/render/resume.sh
rendered frame-007 in 0.95 s
...
rendered frame-011 in 1.20 s
run-checkpoint: ran 5, skipped 7 (verified); skipped steps had taken 4.6 s when they ran
```

## Quick start

In Python, wrap the loop you already have:

```python
from run_checkpoint import Checkpoint, write_json

ck = Checkpoint(".checkpoints/my-job")   # prints how to resume if this run dies
for i, prompt in enumerate(prompts):
    key, out = f"step-{i}", f"answers/{i}.json"
    if ck.done(key, inputs=prompt):        # finished before, and its output still checks out
        continue
    write_json(out, call_model(prompt))    # written to a temp file, then renamed: never half a file
    ck.mark(key, outputs=[out])            # refuses if the output is missing or cut short
```

Run the script again after a crash and it picks up where it stopped. Change a prompt and that one
step runs again. Output of this loop with 4 prompts, run twice with no crash in between:

```
run-checkpoint: 0 step(s) on record; if this run dies, resume with: sh .checkpoints/my-job/resume.sh
run-checkpoint: ran 4, skipped 0 (verified); skipped steps had taken 0.0 s when they ran
run-checkpoint: 4 step(s) on record; if this run dies, resume with: sh .checkpoints/my-job/resume.sh
run-checkpoint: ran 0, skipped 4 (verified); skipped steps had taken 0.0 s when they ran
```

From the shell, one step at a time:

```sh
run-checkpoint run .ck clip-7 --out clip-7.mp4 -- ffmpeg -y -ss 420 -t 60 -i talk.mp4 clip-7.mp4
run-checkpoint status .ck --verify      # what is done, how long it took, how to resume
run-checkpoint check clip-*.mp4         # which of these files are cut short?
```

## Results

Machine: arm64 Mac, Python 3.15.0 (the machine and Python recorded in the results files). Numbers are medians where a run count is given. Reproduce the render table with `python examples/kill_and_resume.py --out /tmp/kr.json`; each bench script is named beside its result.

**Render job** ([`examples/kill_and_resume.py`](examples/kill_and_resume.py), 40 frames, killed after 24 with the next frame started but cut short, median of 3):

| Resume strategy | Time to finish after the kill | Frames redone | Broken frames left |
|---|---|---|---|
| Start over | 11.13 s | 40 | 0 |
| Skip a frame if its file exists | 4.08 s | 15 | 1 |
| run-checkpoint | 4.54 s | 16 | 0 |

**Agent-style job** ([`examples/agent_kill_demo.py`](examples/agent_kill_demo.py), 8 calls to Haiku through `claude -p`,
killed with SIGKILL after 5 answers while the 6th call was in flight, one run each,
[`examples/results/agent-kill-demo.json`](examples/results/agent-kill-demo.json)):

| Resume strategy | Model calls on resume | Time to finish | Broken answers |
|---|---|---|---|
| Start over | 8 | 16.72 s | 0 |
| run-checkpoint | 3 | 6.21 s | 0 |

The demo made 23 model calls in total, counting the two killed in flight.

**Half-written files from a real writer** ([`bench/killed_writers.py`](bench/killed_writers.py)): ffmpeg was killed with
SIGKILL while still writing each file. `check` flagged 8 of 9: MP4, MP4 with faststart, MOV, M4A,
GIF, WAV, MKV and WebM. It missed an MKV written with `-flush_packets 1`. That setting makes ffmpeg
write each Matroska Cluster out whole, so the kill landed between two Clusters and the file was
whole up to its last byte. The same 9 commands, given 1 or 2 s of input instead of 60 s or more and
left to finish, produced 9 files, and none was flagged
([`bench/results/killed-writers.json`](bench/results/killed-writers.json)).

**Cut at many lengths** ([`bench/truncation_sweep.py`](bench/truncation_sweep.py), [results](bench/results/truncation-sweep.json)): 20 test files cut short at 50,895
lengths (files up to 10,000 bytes at every length; the one larger file at 400 evenly spaced lengths
plus the last 32 bytes); 50,791 were caught. Each of the 104 misses leaves a valid shorter file:
79 are a JSONL file cut exactly at a line break, 2 are an MKV written to a pipe cut between two
Clusters, and 23 are a WebM recorded by a browser's MediaRecorder cut between two blocks. Once a
step is recorded, the hash in the ledger catches those.

**False alarms** ([`bench/real_files_sweep.py`](bench/real_files_sweep.py), [results](bench/results/real-files-sweep.json), run over `/System/Library /Applications
/opt/homebrew` on macOS with `--per-ext 3000`, up to 3,000 files per extension): 6 of 15,616 shipped files were flagged.
On the 14,475 files with the extensions checked before CAF was added, flagged files went from 21
to 5. The other 16 were whole CAF audio files named `.wav`; a file whose first bytes name a format
is now checked as that format, so they pass. The 1,141 `.caf` files are new to the sweep. All 6
left break the format their name or header claims, checked by hand with `--list`:

- 4 are data files from a Perl module, named `.gif`, with no GIF header at all.
- 1 GIF stops inside its image data: the last sub-block says 130 bytes and 28 are left, with no trailer.
- 1 CAF has 4 bytes after its last chunk, too few to be a chunk (its data size is 4 bytes short).

The folders held no MKV or WebM files, so this sweep does not measure false alarms on those.

**Overhead** ([`bench/overhead.py`](bench/overhead.py), [results](bench/results/overhead.json), 200 steps of 512 KB each): `mark()` takes 0.30 ms
(median) with the default fsync and 4.3 ms with `fsync="full"`. Checking all 200 steps on
restart took 0.040 s with full hashing and 0.005 s with `verify="size"` (files already in the OS
cache).

## Compared with existing tools

Same 40-frame render, same SIGKILL after 24 frames, one run per tool on one Mac (redun was added later, run once more)
([`bench/compare_tools.py`](bench/compare_tools.py), [`bench/results/compare-tools.json`](bench/results/compare-tools.json)).
The damage test runs the job to the end, cuts frame 5 in half, deletes frame 9, and runs it again.
Every final frame is decoded independently to count broken ones.

| Tool | After kill: frames redone | Broken left | Damage: frames redone | Broken left |
|---|---|---|---|---|
| run-checkpoint (Python loop) | 16 | 0 | 2 | 0 |
| run-checkpoint (CLI in a shell loop) | 16 | 0 | 2 | 0 |
| DVC 3.67.1 (`dvc repro`) | 16 | 0 | 0, restored from its cache | 0 |
| Snakemake 9.27.2 (`--rerun-incomplete`) | 16, after a manual `--unlock` | 0 | 1 | 1 |
| joblib 1.6.0 (`Memory.cache`) | 16 | 0 | 0 | 2 |
| Prefect 3.9.6 (task cache on inputs) | 16 | 0 | 0 | 2 |
| redun 0.51.1 (File outputs) | 17 | 0 | 2 | 0 |
| make 3.81, stopped with SIGTERM | 16 | 0 | 1 | 1 |
| make 3.81, stopped with SIGKILL | 15 | 1 | 1 | 1 |
| doit 0.37.0 (dbm, sqlite3 and json backends) | 40 | 0 | 1 | 1 |
| skip a frame if its file exists | 15 | 1 | 1 | 1 |

What this says:

- **Resuming after a kill is not new.** DVC, Snakemake, joblib, Prefect and run-checkpoint all
  redid exactly the 16 missing frames. redun redid 17: the harness counts a frame when it prints,
  and redun records a result only after the task returns, so this is a counting difference, not
  one extra broken frame. doit saves its state at the end of a run, so after a kill
  it redid all 40. make cleans up the half-written file on SIGTERM but cannot on SIGKILL.
- **The difference is what happens to outputs that were damaged after they were recorded.**
  joblib and Prefect cache what the function returned and trust it, so the cut and deleted
  frames stayed broken. make, Snakemake and doit look at whether the output file exists (make
  and Snakemake also compare timestamps), so the cut frame stayed broken. DVC hashes its outputs
  and put both frames back from its cache, rendering none. redun also checks its `File` outputs
  and redid exactly the 2 damaged frames, so it does what run-checkpoint does here, from inside
  a Python script.
- **If you already use DVC, Snakemake or redun, keep using them.** DVC did everything here, and better on
  the damage test. Use run-checkpoint when the job is a plain Python or shell loop and you do not
  want a workflow file, a server, a cache copy of every output, or any dependency. redun needs
  no workflow file, but `pip install redun` brought in 40 other packages on Python 3.12, and your loop has to
  become `@task` functions run by a `Scheduler` with a SQLite database. run-checkpoint keeps your
  loop as it is and adds `done` and `mark`.

The CLI idea is not unique either: agenticaotearoa/checkpoint-run
(1 star when checked) is a standard-library CLI that records a SHA-256 per step artifact and
reruns a step whose file is missing or changed. I read its README and did not run it.

Not measured: durable execution libraries (DBOS, Temporal, Inngest), LangGraph checkpointers and
Luigi. Like joblib and Prefect, the first group records what each step returned, not whether its
files are still whole. Luigi writes outputs atomically but only checks that they exist.

## How it works

1. **A ledger.** `.checkpoints/<job>/ledger.jsonl` gets one line per finished step: its key, how
   long it took, a digest of its inputs, and the size and SHA-256 of each output. Each line
   carries its own checksum, is appended in one write, and is fsynced.
2. **Trust nothing written before a crash.** On restart, `done(key)` is true only if the line is
   intact, the inputs match, and every output is still there with the same size and hash. A torn
   last line (the crash hit mid-append) is ignored and the step runs again.
3. **Format checks.** `mark()` refuses an output that is missing, empty or cut short, even if the
   step exited cleanly. Most checks look for the format's own end marker or structure: PNG (to
   IEND, with chunk checksums), JPEG, GIF, MP4/MOV/M4A (box sizes, the `moov` box, and sample
   offsets that stay inside the file), HEIC/AVIF, ZIP (and DOCX, XLSX, NPZ, wheels), gzip, JSON
   and JSONL. MKV and WebM: a Segment of known size must fit in the file; a Segment of unknown
   size (a live writer, or one killed before it filled the size in) must end on a whole element,
   and a last Cluster of unknown size must hold a block. CAF: every chunk must fit. WebP, WAV and
   AVI only get the length check in their RIFF header. PDF needs the last `%%EOF` to close the
   file, and a linearized PDF must reach the length it states. The first bytes pick the check, so
   a CAF named `.wav` is checked as CAF. Other formats are checked for being non-empty; the hash
   does the rest.
4. **Atomic writes.** `write_bytes`, `write_text`, `write_json` and `atomic_path` write to a temp
   name next to the target, fsync it, then rename it into place, so a crash leaves either the old
   file or the new one.
5. **A resume command.** At start it writes `resume.sh`, which goes back to the same folder and
   runs the same command with the same interpreter, and prints its path.

Python API: `Checkpoint(dir, verify="full"|"size", fsync=True|False|"full")`, `done`, `mark`,
`step(key, fn, *args)`, `result(key)`, `forget(key)`, `summary()`, plus `check_file(path)`.
CLI: `run`, `status`, `verify`, `check`, `forget`.

## Limits

- Each step must own its output files. If several steps list the same file (say, all append to
  one `results.jsonl`), only the last step recorded for it checks its contents, and earlier steps
  only need it to exist. Give each step its own file if you want every step checked.
- It is not a scheduler. Steps run in your order, in your process. Several processes can append
  to one ledger on a local disk (tested with 4 writers); network filesystems were not tested.
- A killed step runs again from its start. Anything it did outside its output files (sent a
  message, paid for a call) happens again, so make such steps safe to repeat.
- It redoes damaged steps; it does not keep a cache to restore them from (DVC does).
- Full hashing reads every recorded output on every start. For many large outputs use
  `verify="size"` (size plus format check).
- Format checks know the formats listed above. A JSONL or text file cut at a line break looks
  whole; the ledger hash still catches it.
- An MKV or WebM of unknown size cut exactly between two elements looks whole, because nothing in
  it says more should follow. Browser recordings, pipe output and files from a killed ffmpeg all
  have unknown size. A killed ffmpeg is still caught when the kill lands inside a Cluster, as in
  the kill test; with `-flush_packets 1` it lands between Clusters and is missed. The cut test
  misses 25 such cuts.
- A CAF whose data chunk size is -1 runs to the end of the file, so a cut inside that chunk passes
  (with a note). 501 of the 1,141 shipped CAF files in the sweep are written that way, so flagging
  it would flag whole files.
- Tested with SIGKILL on macOS (APFS), Python 3.9, 3.10, 3.12, 3.13, 3.14 and 3.15. A real power
  cut was not tested. On macOS the default fsync does not flush the drive's own cache; use
  `fsync="full"` for that (4.3 ms per step here). Either way a lost write is caught by the hash
  check on restart and that step runs again.
- `resume.sh` stores the full command line, and the CLI ledger keeps up to 300 characters of the
  parent command. A secret passed as an argument would be written to disk, so pass secrets in
  environment variables.
- `resume.sh` needs a POSIX shell. Windows is not supported (see Install).

## Development

```sh
git clone https://github.com/real-adi1806/run-checkpoint
cd run-checkpoint
python -m unittest discover -s tests     # 65 tests, a few seconds
```

No linter or formatter is configured. CI runs the same test command on Ubuntu with Python 3.10,
3.12 and 3.13, and on macOS with Python 3.12 and 3.13.

The tests include a job killed with SIGKILL in the middle of a step and restarted, every test file cut
at five points, torn and edited ledger lines, and four processes writing one ledger at once.

## Licence

MIT, see [LICENSE](LICENSE).
