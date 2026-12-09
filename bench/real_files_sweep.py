"""False-alarm check: run check_file over whole files that tools on your machine shipped.

Usage: python bench/real_files_sweep.py DIR [DIR ...] [--out results.json] [--per-ext 5000] [--list]

Every file found is assumed whole (it came with an installed app or OS). Any file
flagged is a false alarm unless it really is broken or mislabelled. The output
groups flagged files by extension and reason and keeps the first bytes of each, so
a mislabelled file can be told from a cut one; it stores no paths. --list prints
the path of each flagged file to the terminal so you can open it.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from run_checkpoint import check_file  # noqa: E402
from run_checkpoint.formats import _BY_EXTENSION  # noqa: E402

MAX_BYTES = 50 * 1024 * 1024


def walk(roots, per_ext):
    counts = collections.Counter()
    for root in roots:
        for folder, _dirs, files in os.walk(root):
            for name in files:
                ext = os.path.splitext(name)[1].lower()
                if ext not in _BY_EXTENSION or counts[ext] >= per_ext:
                    continue
                path = os.path.join(folder, name)
                try:
                    if not os.path.isfile(path) or os.path.getsize(path) > MAX_BYTES:
                        continue
                except OSError:
                    continue
                counts[ext] += 1
                yield ext, path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("roots", nargs="+")
    parser.add_argument("--per-ext", type=int, default=5000)
    parser.add_argument("--out", default=os.path.join(HERE, "results", "real-files-sweep.json"))
    parser.add_argument("--list", action="store_true", help="print the path of each flagged file")
    args = parser.parse_args()
    started = time.time()
    seen = collections.Counter()
    flagged = collections.Counter()
    reasons = collections.Counter()
    notes = collections.Counter()
    details = []
    for ext, path in walk(args.roots, args.per_ext):
        verdict = check_file(path)
        seen[ext] += 1
        if not verdict.ok:
            flagged[ext] += 1
            reasons[f"{ext}: {verdict.reason.split(' (')[0]}"] += 1
            with open(path, "rb") as f:
                head = f.read(8)
            details.append({"ext": ext, "bytes": os.path.getsize(path), "starts_with": head.hex(),
                            "reason": verdict.reason})
            if args.list:
                print(f"flagged: {path}  {verdict.reason}")
        elif verdict.reason != "complete":
            notes[f"{ext}: {verdict.reason}"] += 1
    summary = {"files": sum(seen.values()), "flagged": sum(flagged.values()),
               "seconds": round(time.time() - started, 1),
               "by_extension": {e: {"files": seen[e], "flagged": flagged[e]} for e in sorted(seen)},
               "flag_reasons": dict(reasons.most_common()), "passed_with_note": dict(notes.most_common()),
               "flagged_files": sorted(details, key=lambda d: (d["ext"], d["bytes"]))}
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w") as f:
        json.dump(summary, f, indent=2)
    for e in sorted(seen):
        print(f"{e:<8} {seen[e]:>6} files  {flagged[e]:>4} flagged")
    print(f"\n{summary['flagged']} of {summary['files']} shipped files flagged in {summary['seconds']} s")
    for reason, n in reasons.most_common():
        print(f"  {n:>4}  {reason}")


if __name__ == "__main__":
    main()
