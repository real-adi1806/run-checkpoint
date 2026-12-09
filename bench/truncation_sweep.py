"""Cut every fixture file short at many points and count how many cuts check_file catches.

Usage: python bench/truncation_sweep.py [--out bench/results/truncation-sweep.json]
Every file in tests/fixtures is cut at every byte length when it is small (up to
10,000 bytes) and at 400 evenly spaced lengths plus the last 32 bytes otherwise.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from run_checkpoint import check_file  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(HERE), "tests", "fixtures")
EVERY_LENGTH_UP_TO = 10_000  # bytes; covers every fixture except tone.wav


def cut_points(size: int) -> list:
    if size <= EVERY_LENGTH_UP_TO:
        return list(range(1, size))
    step = size / 400
    points = {max(1, int(i * step)) for i in range(400)}
    points.update(range(size - 32, size))
    return sorted(p for p in points if 0 < p < size)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=os.path.join(HERE, "results", "truncation-sweep.json"))
    args = parser.parse_args()
    rows = []
    started = time.time()
    with tempfile.TemporaryDirectory() as tmp:
        for name in sorted(os.listdir(FIXTURES)):
            src = os.path.join(FIXTURES, name)
            data = open(src, "rb").read()
            whole = check_file(src)
            missed = []
            points = cut_points(len(data))
            for n in points:
                path = os.path.join(tmp, "cut" + os.path.splitext(name)[1])
                with open(path, "wb") as f:
                    f.write(data[:n])
                if check_file(path).ok:
                    missed.append(n)
            rows.append({"file": name, "kind": whole.kind, "bytes": len(data), "whole_file_ok": whole.ok,
                         "cuts_tested": len(points), "cuts_caught": len(points) - len(missed),
                         "missed_at_lengths": missed[:20]})
            print(f"{name:<26} {whole.kind:<6} whole={'ok' if whole.ok else 'BAD'}  "
                  f"caught {len(points) - len(missed)}/{len(points)}"
                  + (f"  missed at {missed[:8]}" if missed else ""))
    total = sum(r["cuts_tested"] for r in rows)
    caught = sum(r["cuts_caught"] for r in rows)
    summary = {"files": len(rows), "whole_files_ok": sum(r["whole_file_ok"] for r in rows),
               "cuts_tested": total, "cuts_caught": caught, "seconds": round(time.time() - started, 2),
               "rows": rows}
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w") as f:
        json.dump(summary, f, indent=2)
    print(f"\n{caught}/{total} cut-short copies caught across {len(rows)} files; "
          f"{summary['whole_files_ok']}/{len(rows)} whole files passed")


if __name__ == "__main__":
    main()
