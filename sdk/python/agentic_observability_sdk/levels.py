"""The live level switch: a watched ``log-level.json`` raises loggers for a time window (PLAN §3.5). No langfuse.

    {"level": "DEBUG", "loggers": ["agent_app"], "until": "2026-12-01T12:15:00Z", "set_by": "jenkins #212"}

* Re-read every few seconds by a daemon thread in each process; no restart, no redeploy.
* Before ``until``, the named loggers (or the root logger, with no ``loggers``) go to ``level``; after it, or
  when the file is deleted, they return to what they were. ``until`` is capped at two hours from when the file
  was read; a file without ``until`` gets 15 minutes.
* Handlers decide where the extra lines go: the file handler takes everything, the console stays at the
  baseline and the OTLP handler at INFO, so DEBUG reaches the files only.
* Each change writes ``log.level_changed`` at INFO (so Loki shows who opened a window, and when it closed).
* A file that doesn't parse is ignored, with one WARNING per version of the file.
* Levels change through ``setLevel()``, which clears Python's per-logger level caches.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import threading
from pathlib import Path

__all__ = ["LevelWatcher", "MAX_WINDOW", "DEFAULT_WINDOW"]

MAX_WINDOW = _dt.timedelta(hours=2)
DEFAULT_WINDOW = _dt.timedelta(minutes=15)
_VALID = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}

log = logging.getLogger("agentic_observability_sdk.levels")


def _utcnow() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


class LevelWatcher:
    def __init__(self, path: "str | os.PathLike", *, interval: float = 5.0) -> None:
        self.path = Path(path)
        self.interval = interval
        self._saved: dict[str, int] = {}          # logger name ("" = root) -> level before the window
        self._active: "dict | None" = None        # the window in force
        self._seen = None                         # (mtime_ns, size) of the last file read
        self._warned = None
        self._stop = threading.Event()
        self._thread: "threading.Thread | None" = None
        self._lock = threading.Lock()

    def start(self) -> "LevelWatcher":
        self.check()
        self._thread = threading.Thread(target=self._run, name="aos-level-watcher", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.check()
            except Exception:     # the watcher must never take the service down
                pass

    # ── one look at the file ────────────────────────────────────────────────

    def check(self, now: "_dt.datetime | None" = None) -> None:
        now = now or _utcnow()
        with self._lock:
            try:
                st = self.path.stat()
                version = (st.st_mtime_ns, st.st_size)
            except FileNotFoundError:
                version = None
            if version is None:
                self._seen = None
                if self._active:
                    self._revert("removed")
                return
            if version != self._seen:
                self._seen = version
                window = self._read(now, version)
                if window is not None:
                    self._apply(window)
                elif self._active:
                    self._revert("invalid")
                return
            if self._active and now >= self._active["until"]:
                self._revert("expired")

    def _read(self, now: _dt.datetime, version) -> "dict | None":
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            level = str(data.get("level", "")).upper()
            if level not in _VALID:
                raise ValueError(f"level {data.get('level')!r} isn't one of {sorted(_VALID)}")
            loggers = data.get("loggers") or []
            if not isinstance(loggers, list) or not all(isinstance(x, str) and x for x in loggers):
                raise ValueError("loggers must be a list of logger names")
            until = data.get("until")
            until = (_dt.datetime.fromisoformat(str(until).replace("Z", "+00:00")) if until
                     else now + DEFAULT_WINDOW)
            if until.tzinfo is None:
                until = until.replace(tzinfo=_dt.timezone.utc)
            until = min(until, now + MAX_WINDOW)
            if until <= now:
                return None
            return {"level": level, "loggers": loggers, "until": until, "set_by": str(data.get("set_by", ""))[:120]}
        except Exception as exc:
            if self._warned != version:
                self._warned = version
                log.warning("log.level_file_invalid", extra={"path": str(self.path), "error": str(exc)[:200]})
            return None

    def _apply(self, window: dict) -> None:
        if self._active:
            self._restore()
        targets = window["loggers"] or [""]
        for name in targets:
            lg = logging.getLogger(name or None)
            self._saved[name] = lg.level
            lg.setLevel(window["level"])
        self._active = window
        log.info("log.level_changed", extra={
            "window_level": window["level"], "loggers": ",".join(window["loggers"]) or "(root)",
            "until": window["until"].isoformat(timespec="seconds"), "set_by": window["set_by"],
            "reason": "window"})

    def _restore(self) -> None:
        for name, level in self._saved.items():
            logging.getLogger(name or None).setLevel(level)
        self._saved.clear()

    def _revert(self, reason: str) -> None:
        window = self._active
        self._restore()
        self._active = None
        log.info("log.level_changed", extra={
            "window_level": "baseline", "loggers": ",".join(window["loggers"]) or "(root)" if window else "",
            "until": "", "set_by": window["set_by"] if window else "", "reason": reason})

    @property
    def active(self) -> "dict | None":
        return self._active
