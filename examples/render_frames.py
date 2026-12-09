"""Render a Mandelbrot zoom as PNG frames in pure Python: a stand-in for any slow per-step job.

Each frame is written as it is computed (IDAT chunk by chunk), the way streaming
encoders write, so killing the job mid-frame leaves a half-written PNG on disk.

    python examples/render_frames.py --frames 40 --mode ckpt     # with run-checkpoint
    python examples/render_frames.py --frames 40 --mode exists   # skip if the file exists
    python examples/render_frames.py --frames 40 --mode none     # redo everything
"""

from __future__ import annotations

import argparse
import os
import struct
import sys
import time
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from run_checkpoint import Checkpoint  # noqa: E402

CENTRE = (-0.743643887037151, 0.131825904205330)


def _chunk(f, kind: bytes, data: bytes) -> None:
    f.write(struct.pack(">I", len(data)) + kind + data)
    f.write(struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))


def _colour(n: int, limit: int) -> bytes:
    if n >= limit:
        return b"\x00\x00\x00"
    t = n / limit
    return bytes((int(9 * (1 - t) * t ** 3 * 255), int(15 * (1 - t) ** 2 * t ** 2 * 255),
                  int(8.5 * (1 - t) ** 3 * t * 255)))


def render_png(path: str, index: int, width: int, height: int, limit: int) -> None:
    scale = 3.0 * (0.9 ** index)
    cx, cy = CENTRE
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
        _chunk(f, b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        comp = zlib.compressobj(6)
        band = []
        for y in range(height):
            row = bytearray(b"\x00")
            ci = cy + (y / height - 0.5) * scale * height / width
            for x in range(width):
                cr = cx + (x / width - 0.5) * scale
                zr = zi = 0.0
                n = 0
                while n < limit and zr * zr + zi * zi <= 4.0:
                    zr, zi = zr * zr - zi * zi + cr, 2 * zr * zi + ci
                    n += 1
                row += _colour(n, limit)
            band.append(bytes(row))
            if len(band) == 8:
                data = comp.compress(b"".join(band))
                band = []
                if data:
                    _chunk(f, b"IDAT", data)
                    f.flush()
        _chunk(f, b"IDAT", comp.compress(b"".join(band)) + comp.flush())
        _chunk(f, b"IEND", b"")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--frames", type=int, default=40)
    p.add_argument("--size", default="160x120")
    p.add_argument("--iterations", type=int, default=400)
    p.add_argument("--mode", choices=("ckpt", "exists", "none"), default="ckpt")
    p.add_argument("--out", default="frames")
    p.add_argument("--state", default=".checkpoints/render")
    args = p.parse_args()
    width, height = (int(v) for v in args.size.split("x"))
    os.makedirs(args.out, exist_ok=True)
    settings = {"size": args.size, "iterations": args.iterations}
    ck = Checkpoint(args.state) if args.mode == "ckpt" else None
    for i in range(args.frames):
        key = f"frame-{i:03d}"
        out = os.path.join(args.out, f"{key}.png")
        if ck is not None and ck.done(key, inputs=settings):
            continue
        if args.mode == "exists" and os.path.exists(out):
            continue
        t0 = time.monotonic()
        render_png(out, i, width, height, args.iterations)
        if ck is not None:
            ck.mark(key, outputs=[out])
        print(f"rendered {key} in {time.monotonic() - t0:.2f} s", flush=True)


if __name__ == "__main__":
    main()
