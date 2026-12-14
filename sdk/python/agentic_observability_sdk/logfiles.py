"""Local log lines: the trace id on every line, JSON-lines files, daily + size rotation (PLAN §3.1). No langfuse.

* :class:`TraceIdFilter` stamps ``trace_id`` / ``span_id`` on each record from the current (or restored)
  context, ``-`` when there's none, so a file line can be found by the trace id Loki and LangFuse show.
* :class:`JsonLinesFormatter`: one record per line, the traceback included as a field, so searching a file for
  a trace id returns whole records, tracebacks too, and lines from several services sort by ``ts``.
* :data:`CONSOLE_FORMAT`: plain text for people reading ``docker logs``, with the trace id.
* :class:`DailyRotatingFile`: rotates at the UTC day boundary **or** at a size cap, gzips rotated files, keeps
  N days. Safe when several processes write one file (Celery's prefork children): writes append, every writer
  holds a shared lock on ``<file>.lock`` from "was it rotated?" to the end of its write, rotation holds it
  exclusively, and every writer reopens the file when it was rotated under it.

  The shared lock is what keeps a line from being lost. Without it a writer could check the file, lose the CPU,
  and write after another process had renamed and gzipped it: the line went into a file about to be deleted
  (1 to 3 lines per run of the two-process test on a loaded machine, 2026-12-09).
"""

from __future__ import annotations

import datetime as _dt
import gzip
import json
import logging
import os
import re
import shutil
import threading
from pathlib import Path

__all__ = ["CONSOLE_FORMAT", "DailyRotatingFile", "JsonLinesFormatter", "TraceIdFilter"]

CONSOLE_FORMAT = "%(asctime)s %(levelname)s %(name)s [%(trace_id)s] %(message)s"

_RECORD_ATTRS = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {
    "message", "asctime", "trace_id", "span_id", "service"}


class TraceIdFilter(logging.Filter):
    """Adds ``trace_id`` and ``span_id`` (``-`` outside a trace) and ``service``. Never drops a record."""

    def __init__(self, service: str = "") -> None:
        super().__init__()
        self.service = service

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "trace_id"):
            trace_id = span_id = "-"
            try:
                from opentelemetry import trace

                ctx = trace.get_current_span().get_span_context()
                if ctx.trace_id:
                    trace_id, span_id = format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")
            except Exception:
                pass
            record.trace_id, record.span_id = trace_id, span_id
        if not hasattr(record, "service"):
            record.service = self.service
        return True


class JsonLinesFormatter(logging.Formatter):
    """``{"ts", "level", "service", "logger", "trace_id", "span_id", "msg", "exc"?, ...extra}`` per line."""

    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": _dt.datetime.fromtimestamp(record.created, _dt.timezone.utc).isoformat(timespec="milliseconds")
                  .replace("+00:00", "Z"),
            "level": record.levelname,
            "service": getattr(record, "service", ""),
            "logger": record.name,
            "trace_id": getattr(record, "trace_id", "-"),
            "span_id": getattr(record, "span_id", "-"),
            "msg": record.getMessage() if isinstance(record.msg, str) or record.args else record.msg,
        }
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            out["exc"] = record.exc_text
        if record.stack_info:
            out["stack"] = record.stack_info
        for key, value in vars(record).items():
            if key in _RECORD_ATTRS or key.startswith("_"):
                continue
            # An extra field named like the line's own (level, msg, ts ...) is kept, renamed, never dropped.
            out[f"extra_{key}" if key in out else key] = value
        return json.dumps(out, ensure_ascii=False, default=str)


try:
    import fcntl as _fcntl
except ImportError:              # Windows: one process per file there (tests, local runs)
    _fcntl = None

SHARED, EXCLUSIVE, UNLOCK = "sh", "ex", "un"


def _lock(fd: int, mode: str) -> None:
    """flock() the lock file. Going from shared to exclusive isn't atomic (the shared lock is dropped first), so
    whoever gets the exclusive lock checks again whether rotation is still due."""
    if _fcntl is not None:
        _fcntl.flock(fd, {SHARED: _fcntl.LOCK_SH, EXCLUSIVE: _fcntl.LOCK_EX, UNLOCK: _fcntl.LOCK_UN}[mode])


class DailyRotatingFile(logging.Handler):
    """``<dir>/<name>``, rotated to ``<name>.<YYYY-MM-DD>.<n>.gz`` at the UTC day boundary or past *max_bytes*;
    rotated files older than *keep_days* are deleted. Multi-process safe (see the module docstring)."""

    def __init__(self, path: "str | os.PathLike", *, max_bytes: int = 50 * 1024 * 1024, keep_days: int = 7,
                 compress: bool = True) -> None:
        super().__init__()
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_bytes, self.keep_days, self.compress = max_bytes, keep_days, compress
        self._io_lock = threading.Lock()
        self._stream = None
        self._ino = None
        self._day = None
        self._lock_fd = None
        self._lock_pid = None
        self._open()

    # ── opening and rotation ─────────────────────────────────────────────────

    def _open(self) -> None:
        self._stream = open(self.path, "a", encoding="utf-8")
        st = os.fstat(self._stream.fileno())
        self._ino = (st.st_dev, st.st_ino)
        self._day = _dt.datetime.fromtimestamp(st.st_mtime if st.st_size else _now(), _dt.timezone.utc).date()

    def _reopen_if_rotated(self) -> None:
        try:
            st = os.stat(self.path)
            same = (st.st_dev, st.st_ino) == self._ino and st.st_ino != 0
        except FileNotFoundError:
            same = False
        if not same:
            self._close_stream()
            self._open()

    def _due(self, incoming: int) -> bool:
        today = _dt.datetime.now(_dt.timezone.utc).date()
        size = self._stream.tell() if self._stream else 0
        return (today != self._day and size > 0) or (size > 0 and size + incoming > self.max_bytes)

    def _lock_file(self) -> int:
        """This process's descriptor of ``<file>.lock``. Opened again after a fork: a child shares its parent's
        descriptor, and with it the parent's flock(), so the child unlocking would unlock the parent too."""
        if self._lock_fd is None or self._lock_pid != os.getpid():
            self._lock_fd = os.open(str(self.path) + ".lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0),
                                    0o644)
            self._lock_pid = os.getpid()
        return self._lock_fd

    def _rotate(self, fd: int, incoming: int) -> "Path | None":
        """Rename the file aside and open a new one, under the exclusive lock; back to shared before returning.
        Returns the renamed file, which no writer can still be writing to (each checks under the shared lock), so
        it is compressed after the lock is released and no process's logging waits for gzip."""
        _lock(fd, EXCLUSIVE)
        try:
            self._reopen_if_rotated()          # another process may have rotated while we waited
            if not self._due(incoming):
                return None
            day = self._day.isoformat()
            n = 1
            while (self.path.parent / f"{self.path.name}.{day}.{n}.gz").exists() or \
                    (self.path.parent / f"{self.path.name}.{day}.{n}").exists():
                n += 1
            target = self.path.parent / f"{self.path.name}.{day}.{n}"
            self._close_stream()
            os.replace(self.path, target)
            self._open()
            return target
        finally:
            _lock(fd, SHARED)

    def _compress_and_prune(self, target: Path) -> None:
        if self.compress:
            with open(target, "rb") as src, gzip.open(str(target) + ".gz", "wb") as dst:
                shutil.copyfileobj(src, dst)
            target.unlink()
        self._prune()

    def _prune(self) -> None:
        cutoff = _dt.datetime.now(_dt.timezone.utc).date() - _dt.timedelta(days=self.keep_days)
        pattern = re.compile(re.escape(self.path.name) + r"\.(\d{4}-\d{2}-\d{2})\.\d+(\.gz)?$")
        for p in self.path.parent.iterdir():
            m = pattern.match(p.name)
            if m and _dt.date.fromisoformat(m.group(1)) < cutoff:
                try:
                    p.unlink()
                except OSError:
                    pass

    def _close_stream(self) -> None:
        if self._stream is not None:
            try:
                self._stream.close()
            finally:
                self._stream = None

    def _close_lock_file(self) -> None:
        if self._lock_fd is not None and self._lock_pid == os.getpid():
            try:
                os.close(self._lock_fd)
            except OSError:
                pass
        self._lock_fd = None

    # ── logging.Handler ──────────────────────────────────────────────────────

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record) + "\n"
            size = len(line.encode("utf-8"))
            rotated = None
            with self._io_lock:
                fd = self._lock_file()
                _lock(fd, SHARED)               # from the check to the end of the write: see the module docstring
                try:
                    self._reopen_if_rotated()
                    if self._due(size):
                        rotated = self._rotate(fd, size)
                    self._stream.write(line)
                    self._stream.flush()
                finally:
                    _lock(fd, UNLOCK)
            if rotated is not None:
                self._compress_and_prune(rotated)
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        with self._io_lock:
            self._close_stream()
            self._close_lock_file()
        super().close()


def _now() -> float:
    import time

    return time.time()
