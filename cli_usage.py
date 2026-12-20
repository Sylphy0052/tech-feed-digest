"""Local accounting for app-initiated Claude processes, independent of feed saves."""
import logging
import sqlite3
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from reader import JST

_path = None
_incomplete_days = set()
_sites = frozenset()
_source = ContextVar("usage_source", default=("共通", 0))
_current = ContextVar("usage_call", default=None)


def incomplete_marker(day):
    return _path.with_name(f"cli_usage-{day}.incomplete")


@contextmanager
def handle_recording_error(day):
    # A locked database must not turn a valid answer into a failed summary.
    try:
        yield
    except sqlite3.Error:
        _incomplete_days.add(day)
        logging.warning("%sのClaude Code利用記録に欠落があります。", day)
        try:
            # Remember the gap across restarts even if the log itself is unavailable.
            incomplete_marker(day).touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
        except OSError:
            logging.warning("%sの集計の欠落を示す印も保存できません。", day)


def initialize(home, sites):
    # Only the application starts accounting. Standalone research scripts do not.
    global _path, _sites
    _path = home / "cli_usage.sqlite"
    _sites = frozenset(sites)
    day = today()
    with handle_recording_error(day), closing(sqlite3.connect(_path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS measurement (id INTEGER PRIMARY KEY, first_day TEXT)")
        db.execute("INSERT OR IGNORE INTO measurement VALUES (1, ?)", (day,))
        db.execute("""CREATE TABLE IF NOT EXISTS calls (
            id INTEGER PRIMARY KEY, day TEXT NOT NULL, purpose TEXT NOT NULL,
            site TEXT NOT NULL, topic INTEGER NOT NULL, status TEXT NOT NULL,
            inputs INTEGER, outputs INTEGER)""")
        db.execute("CREATE INDEX IF NOT EXISTS calls_day ON calls(day)")


def today():
    return datetime.now(JST).date().isoformat()


@contextmanager
def source(site, topic=0):
    # A topic is the public search row number, never a query or a feed label.
    safe = site if isinstance(site, str) and site in _sites else "共通"
    token = _source.set((safe, topic if topic in (1, 2, 3) else 0))
    try:
        yield
    finally:
        _source.reset(token)


@dataclass
class Call:
    purpose: str
    day: str | None = None
    row: int | None = None
    inputs: int | None = None
    outputs: int | None = None
    interrupted: bool = False

    def insert(self, status):
        with closing(sqlite3.connect(_path)) as db, db:
            return db.execute("INSERT INTO calls(day,purpose,site,topic,status) VALUES (?,?,?,?,?)",
                              (self.day, self.purpose, *_source.get(), status)).lastrowid

    def finish(self, status):
        if self.row is None:
            return
        with closing(sqlite3.connect(_path)) as db, db:
            db.execute("UPDATE calls SET status=?, inputs=?, outputs=? WHERE id=?",
                       ("interrupted" if self.interrupted else status, self.inputs, self.outputs, self.row))


@contextmanager
def operation(purpose):
    """Wrap one request through validation of its reply, including pre-launch skips."""
    if _path is None:
        yield
        return
    call = Call(purpose)
    token = _current.set(call)
    status = "interrupted"
    try:
        yield
        status = "success"
    except Exception:
        status = "failed"
        raise
    finally:
        _current.reset(token)
        if call.day is None:
            call.day = today()
            with handle_recording_error(call.day):
                call.insert("skipped")
        else:
            with handle_recording_error(call.day):
                call.finish(status)


def started():
    call = _current.get()
    if call is not None:
        # Leave this row unconfirmed if the app dies before it can record the result.
        call.day = today()
        with handle_recording_error(call.day):
            call.row = call.insert("pending")


def interrupt():
    call = _current.get()
    if call is not None:
        call.interrupted = True


def read_usage(event):
    call = _current.get()
    data = event.get("usage")
    if call is None or event.get("type") != "result" or not isinstance(data, dict):
        return

    def count(key):
        value = data.get(key)
        return value if type(value) is int and 0 <= value < 2**63 else None

    # Only the final cumulative result. Intermediate messages can repeat usage.
    call.inputs = count("input_tokens")
    call.outputs = count("output_tokens")


def snapshot(day):
    """Read one JST day, including calls made outside scheduled collection."""
    last = today()
    if not day:
        day = last
    if not isinstance(day, str) or len(day) != 10 or date.fromisoformat(day).isoformat() != day:
        raise ValueError("実行日を確認してください。")
    if _path is None:
        return dict(day=day, unavailable=True)
    try:
        incomplete = day in _incomplete_days or incomplete_marker(day).exists()
        with closing(sqlite3.connect(_path, timeout=0.5)) as db:
            db.row_factory = sqlite3.Row
            first = db.execute("SELECT first_day FROM measurement WHERE id=1").fetchone()
            if not incomplete and (not first or not first[0] <= day <= last):
                return dict(day=day, measured=False)
            rows = db.execute("""
                SELECT purpose, COUNT(*) - SUM(status='skipped') AS calls,
                       SUM(status='success') AS success, SUM(status='failed') AS failed,
                       SUM(status='interrupted') AS interrupted, SUM(status='pending') AS pending,
                       SUM(status='skipped') AS skipped, SUM(inputs) AS inputs, SUM(outputs) AS outputs,
                       SUM(status!='skipped' AND (inputs IS NULL OR outputs IS NULL)) AS missing
                FROM calls WHERE day=? GROUP BY purpose ORDER BY calls DESC, purpose
            """, (day,))
            return dict(day=day, measured=True, incomplete=incomplete, rows=[dict(row) for row in rows])
    except (OSError, sqlite3.Error):
        return dict(day=day, unavailable=True)


def weekly(day):
    """Compare two JST weeks without counting requests skipped before launch."""
    last = today()
    if not isinstance(day, str) or len(day) != 10 or date.fromisoformat(day).isoformat() != day:
        raise ValueError("週に含まれる日付を指定してください。")
    selected = date.fromisoformat(day)
    if day > last or selected.toordinal() <= 7:
        raise ValueError("前週と比較できる日付を指定してください。")
    monday = selected - timedelta(days=selected.weekday())
    weeks = []
    for start in (monday, monday - timedelta(days=7)):
        weeks.append(dict(first=start.isoformat(), last=min(last, (start + timedelta(days=6)).isoformat()),
                          rows=[]))
    if _path is None:
        return dict(weeks=weeks, unavailable=True)
    try:
        with closing(sqlite3.connect(_path, timeout=0.5)) as db:
            db.row_factory = sqlite3.Row
            first = db.execute("SELECT first_day FROM measurement WHERE id=1").fetchone()
            if not first:
                return dict(weeks=weeks, unavailable=True)
            for week in weeks:
                start = date.fromisoformat(week["first"])
                days = [(start + timedelta(days=i)).isoformat() for i in range(7)]
                week["measuredFrom"] = first[0]
                week["incomplete"] = any(d in _incomplete_days or incomplete_marker(d).exists()
                                         for d in days if d <= week["last"])
                rows = db.execute("""
                    SELECT purpose, site, topic, COUNT(*) AS calls,
                           SUM(inputs) AS inputs, SUM(outputs) AS outputs,
                           SUM(inputs IS NULL OR outputs IS NULL) AS missing
                    FROM calls WHERE day BETWEEN ? AND ? AND status != 'skipped'
                    GROUP BY purpose, site, topic ORDER BY purpose, site, topic
                """, (week["first"], week["last"]))
                week["rows"] = [dict(row) for row in rows]
    except (OSError, sqlite3.Error):
        return dict(weeks=weeks, unavailable=True)
    return dict(weeks=weeks)
