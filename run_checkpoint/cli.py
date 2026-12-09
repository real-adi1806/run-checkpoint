"""Command line: status, verify, check, run, forget."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import statistics
import subprocess
import sys
from typing import List, Optional

from . import __version__
from .core import LEDGER, RESUME, Checkpoint, IncompleteOutput
from .formats import SUPPORTED, check_file

_SHELLS = {"sh", "bash", "zsh", "fish", "dash", "ksh", "tcsh", "csh"}


def _err(message: str) -> None:
    print(f"run-checkpoint: {message}", file=sys.stderr, flush=True)


def _parent_command() -> Optional[str]:
    """The script that called `run-checkpoint run`, as ps shows it (best effort)."""
    try:
        out = subprocess.run(["ps", "-o", "args=", "-p", str(os.getppid())],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    words = out.split()
    if not words or words[0].startswith("-"):
        return None
    if os.path.basename(words[0]) in _SHELLS and (len(words) == 1 or words[1] == "-c"):
        return None  # an interactive shell or a one-off `sh -c` string, not a script to rerun
    return out[:300]


def cmd_check(args: argparse.Namespace) -> int:
    bad = 0
    for path in args.files:
        v = check_file(path, allow_empty=args.allow_empty)
        bad += not v.ok
        print(f"{'ok ' if v.ok else 'BAD'}  {v.kind:<7} {path}  {'' if v.ok else v.reason}".rstrip())
    return 1 if bad else 0


def cmd_status(args: argparse.Namespace, verify_only: bool = False) -> int:
    if not os.path.exists(os.path.join(args.dir, LEDGER)):
        _err(f"no ledger in {args.dir}")
        return 2
    ck = Checkpoint(args.dir, quiet=True, resume_cmd=False)
    records = ck.records
    secs = [r["secs"] for r in records.values() if isinstance(r.get("secs"), (int, float))]
    failures = {}
    if args.verify or verify_only:
        failures = {k: p for k in records if (p := ck.problem(k)) is not None}
    resume_file = os.path.join(args.dir, RESUME)
    resume = None
    if os.path.exists(resume_file):
        with open(resume_file, encoding="utf-8") as f:
            body = [ln for ln in f.read().splitlines() if ln and not ln.startswith("#")]
        runs = " ; ".join(ln.replace(" || exit 1", "").replace("exec ", "", 1) for ln in body)
        resume = f"sh {resume_file}\n  which runs: {runs}"
    else:
        parents = [r["meta"]["parent"] for r in sorted(records.values(), key=lambda r: r.get("at", ""))
                   if r.get("meta", {}).get("parent")]
        if parents:
            resume = f"rerun the script that calls run-checkpoint, last seen as: {parents[-1]}"
    last = max(records.values(), key=lambda r: r.get("at", ""), default=None)
    if args.json:
        print(json.dumps({"steps": len(records), "torn_lines": ck.torn,
                          "recorded_secs": round(sum(secs), 3), "failures": failures,
                          "verified": bool(args.verify or verify_only), "resume": resume,
                          "last": last and last["key"]}, indent=2))
    else:
        print(f"ledger: {os.path.join(args.dir, LEDGER)}")
        print(f"steps on record: {len(records)}" + (f" ({ck.torn} torn line(s) ignored)" if ck.torn else ""))
        if secs:
            print(f"recorded step time: {sum(secs):.2f} s total, median {statistics.median(secs):.2f} s")
        if last:
            print(f"last step: {last['key']} at {last.get('at')}")
        if args.verify or verify_only:
            print(f"verified: {len(records) - len(failures)} of {len(records)} still check out")
            for key, problem in failures.items():
                print(f"  would redo {key}: {problem}")
        if resume:
            print(f"resume: {resume}")
    return 1 if failures else 0


def cmd_run(args: argparse.Namespace) -> int:
    if not args.cmd:
        _err("give the command after --, e.g. run-checkpoint run DIR KEY --out a.png -- render a.png")
        return 2
    ck = Checkpoint(args.dir, quiet=True, resume_cmd=False)
    inputs = args.inputs if args.inputs is not None else ck_inputs_default(args)
    if ck.done(args.key, inputs):
        _err(f"skip {args.key} (done before, outputs verified)")
        return 0
    if args.key in ck.rejected:
        _err(f"redoing {args.key}: {ck.rejected[args.key]}")
    try:
        code = subprocess.call(args.cmd)
    except OSError as exc:
        _err(f"{args.key}: could not start {args.cmd[0]!r}: {exc}")
        return 127
    if code != 0:
        _err(f"{args.key} failed with exit code {code}; not marked done")
        return code
    parent = _parent_command()
    try:
        ck.mark(args.key, outputs=args.out, allow_empty=args.allow_empty,
                meta={"parent": parent} if parent else None)
    except IncompleteOutput as exc:
        _err(str(exc))
        return 3
    _err(f"done {args.key} in {ck.records[args.key]['secs']:.2f} s")
    return 0


def ck_inputs_default(args: argparse.Namespace) -> str:
    """By default a shell step's inputs are its command line: change the command, it reruns."""
    return shlex.join(args.cmd)


def cmd_forget(args: argparse.Namespace) -> int:
    ck = Checkpoint(args.dir, quiet=True, resume_cmd=False)
    for key in args.keys:
        ck.forget(key)
        _err(f"forgot {key}; it will run again")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="run-checkpoint",
        description="Resume long multi-step jobs: skip steps that finished, redo ones that did not.")
    p.add_argument("--version", action="version", version=f"run-checkpoint {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("status", help="what is on record, how long it took, how to resume")
    s.add_argument("dir")
    s.add_argument("--verify", action="store_true", help="also re-check every recorded output")
    s.add_argument("--json", action="store_true")

    v = sub.add_parser("verify", help="re-check every recorded output; exit 1 if any would be redone")
    v.add_argument("dir")
    v.add_argument("--json", action="store_true")

    c = sub.add_parser("check", help=f"is each file whole? knows: {', '.join(SUPPORTED)}")
    c.add_argument("files", nargs="+")
    c.add_argument("--allow-empty", action="store_true")

    r = sub.add_parser("run", help="run one shell step unless it is already done: run DIR KEY --out F -- CMD ...")
    r.add_argument("dir")
    r.add_argument("key")
    r.add_argument("--out", action="append", default=[], help="output file the step must produce (repeatable)")
    r.add_argument("--inputs", help="text whose change forces a rerun (default: the command line)")
    r.add_argument("--allow-empty", action="store_true")

    f = sub.add_parser("forget", help="drop steps from the record so they run again")
    f.add_argument("dir")
    f.add_argument("keys", nargs="+")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    rest: List[str] = []
    if "--" in argv:  # everything after the first -- is the step's own command
        cut = argv.index("--")
        argv, rest = argv[:cut], argv[cut + 1:]
    args = build_parser().parse_args(argv)
    args.cmd = rest
    if args.command == "check":
        return cmd_check(args)
    if args.command == "status":
        return cmd_status(args)
    if args.command == "verify":
        args.verify = True
        return cmd_status(args, verify_only=True)
    if args.command == "run":
        return cmd_run(args)
    return cmd_forget(args)


if __name__ == "__main__":
    sys.exit(main())
