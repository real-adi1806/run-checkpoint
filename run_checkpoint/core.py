"""The ledger: one JSON line per finished step, appended and fsynced as it finishes.

Rule of thumb behind every choice here: trust nothing written before a crash.
A step counts as done only if its ledger line is intact (own checksum) AND every
output it recorded is still there with the same size and SHA-256. Anything else
is redone.
"""

from __future__ import annotations

import atexit
import datetime as _dt
import hashlib
import json
import os
import shlex
import sys
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterable, Iterator, Optional, Tuple

from .formats import check_file

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

LEDGER = "ledger.jsonl"
RESUME = "resume.sh"
_UNSET = object()
_HASH_CHUNK = 1 << 20


class IncompleteOutput(Exception):
    """A step finished but one of its outputs is missing, empty or cut short."""


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(_HASH_CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def digest(value: Any) -> str:
    """Stable short hash of step inputs (any JSON-able value, or bytes)."""
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    else:
        raw = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def _seal(record: Dict[str, Any]) -> str:
    body = json.dumps(record, sort_keys=True, separators=(",", ":"))
    check = hashlib.sha256(body.encode()).hexdigest()[:16]
    return json.dumps({**record, "check": check}, sort_keys=True, separators=(",", ":"))


def _unseal(line: str) -> Optional[Dict[str, Any]]:
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(record, dict) or "key" not in record:
        return None
    check = record.pop("check", None)
    body = json.dumps(record, sort_keys=True, separators=(",", ":"))
    if check != hashlib.sha256(body.encode()).hexdigest()[:16]:
        return None
    return record


def read_ledger(directory: str) -> Tuple[Dict[str, Dict[str, Any]], int]:
    """Return (records by key, number of torn or tampered lines ignored)."""
    records: Dict[str, Dict[str, Any]] = {}
    torn = 0
    try:
        with open(os.path.join(directory, LEDGER), "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().split("\n")
    except FileNotFoundError:
        return records, 0
    for line in lines:
        if not line.strip():
            continue
        record = _unseal(line)
        if record is None:
            torn += 1
        elif record.get("forget"):
            records.pop(record["key"], None)
        else:
            records.pop(record["key"], None)  # re-insert so dict order is ledger order
            records[record["key"]] = record
    return records, torn


def _fsync_fd(fd: int, full: bool) -> None:
    if full and fcntl is not None and hasattr(fcntl, "F_FULLFSYNC"):
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)  # macOS: plain fsync does not flush the drive cache
    else:
        os.fsync(fd)


def _fsync_dir(directory: str) -> None:
    try:
        fd = os.open(directory or ".", os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


@contextmanager
def atomic_path(path: "os.PathLike[str] | str") -> Iterator[str]:
    """Yield a temporary path next to `path`; move it into place only on success.

    The temporary name keeps the extension, so tools that pick a format from it
    (ffmpeg, image libraries) still work: `with atomic_path("a.mp4") as tmp: ...`.
    """
    path = os.fspath(path)
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    stem, ext = os.path.splitext(os.path.basename(path))
    tmp = os.path.join(folder, f".{stem}.part-{os.getpid()}{ext}")
    try:
        yield tmp
        fd = os.open(tmp, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        _fsync_dir(folder)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def write_bytes(path: "os.PathLike[str] | str", data: bytes) -> None:
    with atomic_path(path) as tmp, open(tmp, "wb") as f:
        f.write(data)


def write_text(path: "os.PathLike[str] | str", text: str) -> None:
    write_bytes(path, text.encode("utf-8"))


def write_json(path: "os.PathLike[str] | str", value: Any) -> None:
    write_text(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def current_command() -> list:
    """The command that started this process, with the interpreter as an absolute path."""
    orig = getattr(sys, "orig_argv", None)  # Python 3.10+: keeps flags such as -m
    return [sys.executable] + list(orig[1:] if orig else sys.argv)


def _ends_mid_line(path: str) -> bool:
    """True if the file is non-empty and its last byte is not a newline (a torn last line)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                return False
            f.seek(-1, os.SEEK_END)
            return f.read(1) != b"\n"
    except FileNotFoundError:
        return False


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Checkpoint:
    """Record finished steps of a long job so a restart skips them.

    ck = Checkpoint(".checkpoints/render")
    for i in range(200):
        out = f"frames/{i:03d}.png"
        if ck.done(f"frame-{i}"):
            continue
        render(i, out)
        ck.mark(f"frame-{i}", outputs=[out])
    """

    def __init__(self, directory: "os.PathLike[str] | str", *, verify: str = "full",
                 fsync: "bool | str" = True, quiet: bool = False,
                 resume_cmd: "Optional[Iterable[str]] | bool" = None) -> None:
        if verify not in ("full", "size"):
            raise ValueError("verify must be 'full' (hash outputs) or 'size' (size + format check)")
        self.dir = os.fspath(directory)
        self.verify = verify
        self.fsync = fsync
        self.quiet = quiet
        os.makedirs(self.dir, exist_ok=True)
        self.ledger_path = os.path.join(self.dir, LEDGER)
        self.records, self.torn = read_ledger(self.dir)
        self._torn_tail = _ends_mid_line(self.ledger_path)
        self.on_record_at_start = len(self.records)
        self.skipped: list = []
        self.ran: list = []
        self.rejected: Dict[str, str] = {}
        self.saved_secs = 0.0
        self._clock: Dict[str, Tuple[float, Optional[str]]] = {}
        self._owners: Optional[Dict[str, str]] = None
        self._started = time.monotonic()
        if resume_cmd is not False:
            argv = list(resume_cmd) if resume_cmd else current_command()
            self.resume_path = os.path.join(self.dir, RESUME)
            write_text(self.resume_path, "#!/bin/sh\n# written by run-checkpoint " + _now()
                       + ": reruns the command that started this job\n"
                       + f"cd {shlex.quote(os.getcwd())} || exit 1\nexec {shlex.join(argv)}\n")
            os.chmod(self.resume_path, 0o755)
        else:
            self.resume_path = None
        if not quiet:
            tail = f"; if this run dies, resume with: sh {self.resume_path}" if self.resume_path else ""
            torn = f" ({self.torn} torn ledger line(s) ignored)" if self.torn else ""
            self._say(f"{len(self.records)} step(s) on record{torn}{tail}")
            atexit.register(self.report)

    def _say(self, message: str) -> None:
        if not self.quiet:
            print(f"run-checkpoint: {message}", file=sys.stderr, flush=True)

    def _owner_of(self, path: str) -> Optional[str]:
        """The step recorded last as having made `path` (steps may share one output file)."""
        if self._owners is None:
            self._owners = {os.path.abspath(o["path"]): k
                            for k, r in self.records.items() for o in r.get("outputs", [])}
        return self._owners.get(os.path.abspath(path))

    def problem(self, key: str, inputs: Any = _UNSET) -> Optional[str]:
        """Why `key` cannot be skipped, or None if it is done and verified."""
        record = self.records.get(key)
        if record is None:
            return "not on record"
        if inputs is not _UNSET and record.get("inputs") != digest(inputs):
            return "inputs changed since it ran"
        for out in record.get("outputs", []):
            path = out["path"]
            try:
                size = os.path.getsize(path)
            except OSError:
                return f"{path}: output is missing"
            if self._owner_of(path) != key:
                continue  # a later step also recorded this file; that step checks its content
            if size != out["size"]:
                return f"{path}: size changed from {out['size']} to {size} bytes"
            if self.verify == "full":
                if sha256_file(path) != out["sha256"]:
                    return f"{path}: content changed since it was recorded"
            else:
                verdict = check_file(path, allow_empty=out["size"] == 0)
                if not verdict.ok:
                    return f"{path}: {verdict.reason}"
        return None

    def done(self, key: str, inputs: Any = _UNSET) -> bool:
        """True if `key` finished before and its outputs check out. Otherwise starts its clock."""
        reason = self.problem(key, inputs)
        if reason is None:
            self.skipped.append(key)
            self.saved_secs += self.records[key].get("secs") or 0.0
            return True
        if key in self.records:
            self.rejected[key] = reason
            self._say(f"redoing {key}: {reason}")
        self._clock[key] = (time.monotonic(), None if inputs is _UNSET else digest(inputs))
        return False

    def mark(self, key: str, outputs: Iterable["os.PathLike[str] | str"] = (), result: Any = None,
             inputs: Any = _UNSET, secs: Optional[float] = None, allow_empty: bool = False,
             meta: Optional[Dict[str, Any]] = None) -> None:
        """Record `key` as finished. Refuses (IncompleteOutput) if an output is missing or cut short."""
        outs = []
        for p in outputs:
            path = os.fspath(p)
            verdict = check_file(path, allow_empty=allow_empty)
            if not verdict.ok:
                raise IncompleteOutput(f"{key}: {path}: {verdict.reason}; step not marked done")
            outs.append({"path": path, "size": os.path.getsize(path),
                         "sha256": sha256_file(path), "kind": verdict.kind})
        started, pending = self._clock.pop(key, (None, None))
        if secs is None and started is not None:
            secs = time.monotonic() - started
        record: Dict[str, Any] = {"v": 1, "key": key, "at": _now(), "outputs": outs,
                                  "secs": None if secs is None else round(secs, 3)}
        tag = digest(inputs) if inputs is not _UNSET else pending
        if tag is not None:
            record["inputs"] = tag
        if result is not None:
            record["result"] = result
        if meta:
            record["meta"] = meta
        try:
            line = _seal(record)
        except (TypeError, ValueError) as exc:
            raise TypeError(f"{key}: result must be JSON-serialisable ({exc})") from None
        self._append(line)
        self.records.pop(key, None)
        self.records[key] = record
        self._owners = None
        self.ran.append(key)

    def result(self, key: str) -> Any:
        return self.records[key].get("result")

    def step(self, key: str, fn, *args, outputs: Iterable = (), inputs: Any = _UNSET, **kwargs) -> Any:
        """Run fn(*args, **kwargs) unless `key` is done; return its (recorded) result."""
        if self.done(key, inputs):
            return self.result(key)
        value = fn(*args, **kwargs)
        self.mark(key, outputs=outputs, result=value)
        return value

    def forget(self, key: str) -> None:
        self._append(_seal({"v": 1, "key": key, "forget": True, "at": _now()}))
        self.records.pop(key, None)
        self._owners = None

    def _append(self, line: str) -> None:
        new = not os.path.exists(self.ledger_path)
        if self._torn_tail:  # start on a fresh line, or this record joins the torn one
            line = "\n" + line
            self._torn_tail = False
        fd = os.open(self.ledger_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
            if self.fsync:
                _fsync_fd(fd, full=self.fsync == "full")
        finally:
            os.close(fd)
        if new and self.fsync:
            _fsync_dir(self.dir)

    def summary(self) -> Dict[str, Any]:
        return {
            "on_record_at_start": self.on_record_at_start,
            "skipped": len(self.skipped),
            "ran": len(self.ran),
            "rejected": dict(self.rejected),
            "torn_lines": self.torn,
            "recorded_secs_of_skipped": round(self.saved_secs, 3),
            "this_run_secs": round(time.monotonic() - self._started, 3),
        }

    def report(self) -> None:
        s = self.summary()
        redo = f", redid {len(s['rejected'])} that failed checks" if s["rejected"] else ""
        self._say(f"ran {s['ran']}, skipped {s['skipped']} (verified){redo}; "
                  f"skipped steps had taken {s['recorded_secs_of_skipped']:.1f} s when they ran")
