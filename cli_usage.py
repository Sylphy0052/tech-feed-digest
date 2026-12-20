"""Local accounting for app-initiated Claude processes, independent of feed saves."""
import logging
import sqlite3
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime

from reader import JST

_path = None
_incomplete = False
_sites = frozenset()
_source = ContextVar("usage_source", default=("共通", 0))
_current = ContextVar("usage_call", default=None)


@contextmanager
def record():
    # An unavailable log must not turn a valid answer into a failed summary.
    global _incomplete
    try:
        yield
    except sqlite3.Error:
        _incomplete = True
        logging.warning("Claude Codeの利用記録を保存できません。集計に欠落があります。")


def initialize(home, sites):
    # Only the application starts accounting. Standalone research scripts do not.
    global _path, _sites
    _path = home / "cli_usage.sqlite"
    _sites = frozenset(sites)
    with record(), closing(sqlite3.connect(_path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS measurement (id INTEGER PRIMARY KEY, first_day TEXT)")
        db.execute("INSERT OR IGNORE INTO measurement VALUES (1, ?)", (today(),))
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
    launched: bool = False
    row: int | None = None
    inputs: int | None = None
    outputs: int | None = None
    interrupted: bool = False

    def insert(self, status):
        with closing(sqlite3.connect(_path)) as db, db:
            return db.execute("INSERT INTO calls(day,purpose,site,topic,status) VALUES (?,?,?,?,?)",
                              (today(), self.purpose, *_source.get(), status)).lastrowid

    def finish(self, status):
        if not self.launched:
            self.insert("skipped")
            return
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
        with record():
            call.finish(status)


def started():
    call = _current.get()
    if call is not None:
        # Leave this row unconfirmed if the app dies before it can record the result.
        call.launched = True
        with record():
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
        with closing(sqlite3.connect(_path, timeout=0.5)) as db:
            db.row_factory = sqlite3.Row
            first = db.execute("SELECT first_day FROM measurement WHERE id=1").fetchone()
            if not first or not first[0] <= day <= last:
                return dict(day=day, measured=False)
            rows = db.execute("""
                SELECT purpose, COUNT(*) - SUM(status='skipped') AS calls,
                       SUM(status='success') AS success, SUM(status='failed') AS failed,
                       SUM(status='interrupted') AS interrupted, SUM(status='pending') AS pending,
                       SUM(status='skipped') AS skipped, SUM(inputs) AS inputs, SUM(outputs) AS outputs,
                       SUM(status!='skipped' AND (inputs IS NULL OR outputs IS NULL)) AS missing
                FROM calls WHERE day=? GROUP BY purpose ORDER BY calls DESC, purpose
            """, (day,))
            return dict(day=day, measured=True, incomplete=_incomplete, rows=[dict(row) for row in rows])
    except sqlite3.Error:
        return dict(day=day, unavailable=True)
