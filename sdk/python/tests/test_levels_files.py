"""The level switch file and the log files (PLAN §3.1, §3.5). In-process; no network.

Run from sdk/python:  pytest tests
"""

import datetime as dt
import gzip
import json
import logging
import os
import time

import pytest

from agentic_observability_sdk.levels import MAX_WINDOW, LevelWatcher
from agentic_observability_sdk.logfiles import DailyRotatingFile, JsonLinesFormatter, TraceIdFilter
from agentic_observability_sdk.propagation import trace_context
from agentic_observability_sdk.testing import capture_logs

NOW = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)


def write(path, **data):
    path.write_text(json.dumps(data), encoding="utf-8")
    # A new version every call, even within the filesystem's timestamp resolution.
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000 * (1 + int(time.time() * 1000) % 1000)))


@pytest.fixture
def named():
    lg = logging.getLogger("app.window")
    lg.setLevel(logging.NOTSET)
    root_level = logging.getLogger().level
    yield lg
    lg.setLevel(logging.NOTSET)
    logging.getLogger().setLevel(root_level)


# ── The level switch ─────────────────────────────────────────────────────────


def test_a_window_raises_the_named_loggers_then_reverts_on_expiry(tmp_path, named):
    f = tmp_path / "log-level.json"
    w = LevelWatcher(f)
    write(f, level="DEBUG", loggers=["app.window"], until="2026-12-01T12:15:00Z", set_by="jenkins #1 (me)")
    with capture_logs() as records:
        w.check(NOW)
        assert named.level == logging.DEBUG
        w.check(NOW + dt.timedelta(minutes=10))
        assert named.level == logging.DEBUG
        w.check(NOW + dt.timedelta(minutes=16))
        assert named.level == logging.NOTSET
    changes = [r for r in records if r.getMessage() == "log.level_changed"]
    assert [(c.window_level, c.reason) for c in changes] == [("DEBUG", "window"), ("baseline", "expired")]
    assert changes[0].set_by == "jenkins #1 (me)" and changes[0].loggers == "app.window"


def test_no_loggers_means_the_root_logger(tmp_path, named):
    f = tmp_path / "log-level.json"
    root = logging.getLogger()
    before = root.level
    w = LevelWatcher(f)
    write(f, level="DEBUG", until="2026-12-01T12:05:00Z")
    w.check(NOW)
    assert root.level == logging.DEBUG
    f.unlink()
    w.check(NOW)
    assert root.level == before


def test_until_is_capped_at_two_hours_and_defaults_to_fifteen_minutes(tmp_path, named):
    f = tmp_path / "log-level.json"
    w = LevelWatcher(f)
    write(f, level="DEBUG", loggers=["app.window"], until="2027-01-01T00:00:00Z")
    w.check(NOW)
    assert w.active["until"] == NOW + MAX_WINDOW
    write(f, level="DEBUG", loggers=["app.window"])
    w.check(NOW)
    assert w.active["until"] == NOW + dt.timedelta(minutes=15)


def test_a_bad_file_is_ignored_with_one_warning_and_ends_a_window(tmp_path, named):
    f = tmp_path / "log-level.json"
    w = LevelWatcher(f)
    write(f, level="DEBUG", loggers=["app.window"], until="2026-12-01T12:15:00Z")
    w.check(NOW)
    with capture_logs() as records:
        write(f, level="LOUD", loggers=["app.window"])
        w.check(NOW)
        w.check(NOW + dt.timedelta(seconds=5))
    assert named.level == logging.NOTSET
    assert len([r for r in records if r.getMessage() == "log.level_file_invalid"]) == 1


def test_a_new_window_replaces_the_old_one_cleanly(tmp_path, named):
    other = logging.getLogger("app.other")
    other.setLevel(logging.NOTSET)
    f = tmp_path / "log-level.json"
    w = LevelWatcher(f)
    write(f, level="DEBUG", loggers=["app.window"], until="2026-12-01T12:15:00Z")
    w.check(NOW)
    write(f, level="DEBUG", loggers=["app.other"], until="2026-12-01T12:15:00Z")
    w.check(NOW)
    assert named.level == logging.NOTSET and other.level == logging.DEBUG
    f.unlink()
    w.check(NOW)
    assert other.level == logging.NOTSET


def test_an_expired_window_isnt_applied(tmp_path, named):
    f = tmp_path / "log-level.json"
    w = LevelWatcher(f)
    write(f, level="DEBUG", loggers=["app.window"], until="2026-12-01T11:00:00Z")
    w.check(NOW)
    assert named.level == logging.NOTSET and w.active is None


# ── Files ────────────────────────────────────────────────────────────────────


def _handler(path, **kw):
    h = DailyRotatingFile(path, **kw)
    h.setFormatter(JsonLinesFormatter())
    h.addFilter(TraceIdFilter("svc"))
    return h


def _emit(h, msg, **extra):
    rec = logging.LogRecord("app", logging.INFO, __file__, 1, msg, None, None)
    for k, v in extra.items():
        setattr(rec, k, v)
    for f in h.filters:
        f.filter(rec)
    h.handle(rec)


def test_json_lines_carry_the_trace_id_fields_and_the_traceback(tmp_path):
    h = _handler(tmp_path / "svc.log")
    try:
        with trace_context({"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"}):
            _emit(h, "turn.done", ms=412, cited=3)
        try:
            raise ValueError("bad")
        except ValueError:
            import sys
            rec = logging.LogRecord("app", logging.ERROR, __file__, 1, "turn.failed", None, sys.exc_info())
            for f in h.filters:
                f.filter(rec)
            h.handle(rec)
    finally:
        h.close()
    done, failed = [json.loads(x) for x in (tmp_path / "svc.log").read_text(encoding="utf-8").splitlines()]
    assert done["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736" and done["span_id"] == "00f067aa0ba902b7"
    assert (done["msg"], done["ms"], done["cited"], done["service"], done["level"]) == ("turn.done", 412, 3, "svc",
                                                                                     "INFO")
    assert done["ts"].endswith("Z")
    assert failed["trace_id"] == "-" and "ValueError: bad" in failed["exc"] and "\n" not in json.dumps(failed)[1:-1]


def test_an_extra_field_named_like_a_line_field_is_renamed_not_dropped(tmp_path):
    h = _handler(tmp_path / "svc.log")
    try:
        _emit(h, "event", level="DEBUG", ts="mine")
    finally:
        h.close()
    line = json.loads((tmp_path / "svc.log").read_text(encoding="utf-8"))
    assert line["level"] == "INFO" and line["extra_level"] == "DEBUG" and line["extra_ts"] == "mine"


def test_rotation_at_the_size_cap_gzips_and_keeps_writing(tmp_path):
    h = _handler(tmp_path / "svc.log", max_bytes=400)
    try:
        for i in range(12):
            _emit(h, f"line {i} " + "x" * 60)
    finally:
        h.close()
    rotated = sorted(p.name for p in tmp_path.iterdir() if p.name.endswith(".gz"))
    assert rotated and all(n.startswith("svc.log.") for n in rotated)
    lines = []
    for p in sorted(tmp_path.glob("svc.log.*.gz"), key=lambda p: int(p.name.split(".")[-2])):
        lines += gzip.decompress(p.read_bytes()).decode().splitlines()
    lines += (tmp_path / "svc.log").read_text(encoding="utf-8").splitlines()
    assert [json.loads(x)["msg"].split()[1] for x in lines] == [str(i) for i in range(12)]


def test_a_file_from_an_earlier_day_rotates_on_the_first_write(tmp_path):
    path = tmp_path / "svc.log"
    path.write_text('{"msg": "yesterday"}\n', encoding="utf-8")
    old = time.time() - 86400 * 2
    os.utime(path, (old, old))
    h = _handler(path)
    try:
        _emit(h, "today")
    finally:
        h.close()
    day = dt.datetime.fromtimestamp(old, dt.timezone.utc).date().isoformat()
    assert gzip.decompress((tmp_path / f"svc.log.{day}.1.gz").read_bytes()).decode().strip() == '{"msg": "yesterday"}'
    assert json.loads(path.read_text(encoding="utf-8"))["msg"] == "today"


def test_old_rotated_files_are_pruned(tmp_path):
    old = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    recent = (dt.date.today() - dt.timedelta(days=1)).isoformat()
    (tmp_path / f"svc.log.{old}.1.gz").write_bytes(b"")
    (tmp_path / f"svc.log.{recent}.1.gz").write_bytes(b"")
    (tmp_path / "other.log.2020-01-01.1.gz").write_bytes(b"")
    h = _handler(tmp_path / "svc.log", max_bytes=100, keep_days=7)
    try:
        for i in range(4):
            _emit(h, "x" * 80)
    finally:
        h.close()
    names = {p.name for p in tmp_path.iterdir()}
    assert f"svc.log.{old}.1.gz" not in names and f"svc.log.{recent}.1.gz" in names
    assert "other.log.2020-01-01.1.gz" in names               # not ours


posix_only = pytest.mark.skipif(os.name != "posix", reason="renaming an open file and flock need POSIX")


@posix_only
def test_a_writer_reopens_a_file_rotated_under_it(tmp_path):
    path = tmp_path / "svc.log"
    a = _handler(path)
    try:
        _emit(a, "before")
        os.replace(path, tmp_path / "svc.log.moved")         # another process rotated it
        _emit(a, "after")
    finally:
        a.close()
    assert json.loads((tmp_path / "svc.log.moved").read_text().strip())["msg"] == "before"
    assert json.loads(path.read_text().strip())["msg"] == "after"


@posix_only
def test_two_processes_share_one_file_through_rotations_without_losing_a_line(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    code = f"""
import logging, sys
sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})
from agentic_observability_sdk.logfiles import DailyRotatingFile, JsonLinesFormatter
h = DailyRotatingFile({str(tmp_path / "svc.log")!r}, max_bytes=4000, compress=True)
h.setFormatter(JsonLinesFormatter())
for i in range(400):
    h.handle(logging.LogRecord("app", logging.INFO, "", 0, sys.argv[1] + "-" + str(i), None, None))
h.close()
"""
    procs = [subprocess.Popen([sys.executable, "-c", code, name]) for name in ("a", "b")]
    assert [p.wait(timeout=60) for p in procs] == [0, 0]
    lines = []
    for p in tmp_path.iterdir():
        if p.name.endswith(".gz"):
            lines += gzip.decompress(p.read_bytes()).decode().splitlines()
        elif p.name == "svc.log" or (p.name.startswith("svc.log.") and not p.name.endswith(".lock")):
            lines += p.read_text().splitlines()
    msgs = sorted(json.loads(x)["msg"] for x in lines)
    assert msgs == sorted([f"a-{i}" for i in range(400)] + [f"b-{i}" for i in range(400)])
    assert len(list(tmp_path.glob("svc.log.*.gz"))) > 3


def _read_all_lines(folder):
    lines = []
    for p in folder.iterdir():
        if p.name.endswith(".gz"):
            lines += gzip.decompress(p.read_bytes()).decode().splitlines()
        elif p.name == "svc.log" or (p.name.startswith("svc.log.") and not p.name.endswith(".lock")):
            lines += p.read_text().splitlines()
    return lines


@posix_only
def test_four_writers_through_many_rotations_lose_no_line(tmp_path):
    """The race the shared lock closes (2026-12-09): a writer checked the file, then wrote after another process
    had renamed and gzipped it, so the line went into a file about to be deleted. Before the fix the two-process
    test above lost 1 to 3 lines in about one run in four on a loaded machine; four writers and a small size cap
    make the window wide enough to show it without outside load."""
    import subprocess
    import sys
    from pathlib import Path

    code = f"""
import logging, sys
sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})
from agentic_observability_sdk.logfiles import DailyRotatingFile, JsonLinesFormatter
h = DailyRotatingFile({str(tmp_path / "svc.log")!r}, max_bytes=1500, compress=True)
h.setFormatter(JsonLinesFormatter())
for i in range(600):
    h.handle(logging.LogRecord("app", logging.INFO, "", 0, sys.argv[1] + "-" + str(i), None, None))
h.close()
"""
    names = ("a", "b", "c", "d")
    procs = [subprocess.Popen([sys.executable, "-c", code, name]) for name in names]
    assert [p.wait(timeout=120) for p in procs] == [0] * len(names)
    msgs = sorted(json.loads(x)["msg"] for x in _read_all_lines(tmp_path))
    expected = sorted(f"{n}-{i}" for n in names for i in range(600))
    assert len(msgs) == len(expected), f"{len(expected) - len(msgs)} line(s) lost"
    assert msgs == expected


@posix_only
def test_a_forked_child_locks_through_its_own_descriptor(tmp_path):
    """A forked child shares its parent's descriptor of the lock file, and with it the parent's flock(): the child
    unlocking would release the parent's lock. So each process opens its own."""
    h = DailyRotatingFile(tmp_path / "svc.log", max_bytes=10_000)
    h.setFormatter(JsonLinesFormatter())
    h.handle(logging.LogRecord("app", logging.INFO, "", 0, "parent", None, None))
    parent_fd = h._lock_fd
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:                                   # child: report the descriptor it locked through
        try:
            h.handle(logging.LogRecord("app", logging.INFO, "", 0, "child", None, None))
            os.write(w, json.dumps([h._lock_fd, h._lock_pid == os.getpid()]).encode())
        finally:
            os._exit(0)
    os.waitpid(pid, 0)
    os.close(w)
    child_fd, child_owns = json.loads(os.read(r, 100))
    os.close(r)
    h.close()
    assert child_owns is True
    assert child_fd != parent_fd
    assert sorted(json.loads(x)["msg"] for x in _read_all_lines(tmp_path)) == ["child", "parent"]
