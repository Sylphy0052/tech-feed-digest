"""Single-user loopback server. Launch with python3 app.py."""
import json
import os
import sqlite3
import time
from threading import Thread
from collect import collect, stamp
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from discovery import search, summarize, investigate
from reader import preview
from notebook import destination, draft

ADDRESS = ("127.0.0.1", 8765)
HOST = "%s:%d" % ADDRESS
PAGE = Path(__file__).parent / "docs" / "demo.html"
HOME = Path.home() / ".local/share/tech-feed-digest"
LIMIT = 32 * 1024 * 1024


def append_history(state, item, entry):
    # Re-read the target under the write lock. Other tabs may have deleted it.
    removed = set(state["removed"])
    if item["key"] in removed or removed.intersection(item.get("members", [])):
        raise ValueError("削除済みの項目には調査結果を追加できません。")
    target = next((x for x in state["items"] if x["key"] == item["key"]), None)
    if target is None:
        item["history"] = []
        state["items"].insert(0, item)
        target = item
    target["history"].append(entry)


def apply_daily(state, settings, today, result):
    if state["settings"].get("daily") != settings or state.get("lastDaily") == today:
        return False
    known = set(state["removed"]) | {x["key"] for x in state["items"]}
    state["items"][:0] = [x for x in result["items"] if x["key"] not in known]
    report = {"stamp": result["stamp"], "message": result["message"]}
    state["runs"] = [report] + state["runs"][:29]
    state["lastDaily"] = today
    return True


def merge_changes(existing, state, discard):
    changes = {x["key"]: x for x in state["items"]}
    known = {x["key"] for x in existing}
    added = [x for x in changes.values() if x["key"] not in known]
    retained = [changes.get(x["key"], x) for x in existing if x["key"] not in discard]
    state["items"] = added + retained


def store(command, payload):
    with sqlite3.connect(HOME / "feed.sqlite") as db:
        db.execute("CREATE TABLE IF NOT EXISTS feed (id INTEGER PRIMARY KEY, version INTEGER, body TEXT)")
        if command in ("save", "history", "daily"):
            db.execute("BEGIN IMMEDIATE")
        if command == "version":
            row = db.execute("SELECT version FROM feed WHERE id=1").fetchone()
            return {"version": row[0] if row else 0}
        row = db.execute("SELECT version, body FROM feed WHERE id=1").fetchone()
        version, body = row or (0, "null")
        if command == "load":
            return dict(version=version, state=json.loads(body))
        if command == "history":
            state = json.loads(body) if row else dict(items=[], removed=[], runs=[], settings=payload["settings"])
            append_history(state, payload["item"], payload["entry"])
        elif command == "daily":
            state = json.loads(body)
            if not apply_daily(state, **payload):
                return
        else:
            if payload.get("version") != version:
                raise ValueError("別の画面で変更されています。再読み込みしてください。")
            state = payload.get("state")
            if not isinstance(state, dict) or not isinstance(state.get("items"), list):
                raise ValueError("保存形式が不正です。")
            if "discard" in payload:
                existing = json.loads(body)["items"] if row else []
                merge_changes(existing, state, set(payload["discard"]))
        db.execute("REPLACE INTO feed VALUES (1,?,?)", (version + 1, json.dumps(state, ensure_ascii=False)))
        if command == "history":
            return dict(version=version + 1, state=state)
        return dict(version=version + 1)


def collect_due():
    state = store("load", {})["state"]
    settings = state and state["settings"].get("daily")
    today, clock = stamp().split()
    if not settings or clock < settings["time"] or state.get("lastDaily") == today:
        return None

    def current():
        latest = store("load", {})["state"]
        return latest["settings"].get("daily") == settings

    result = collect(settings, state, current)
    if result:
        return dict(settings=settings, today=today, result=result)
    return None


def schedule():
    """Run once per JST day while this process is running, even without a browser."""
    pending = None
    while True:
        try:
            if pending is None:
                pending = collect_due()
            if pending:
                # Keep the completed run if SQLite is busy. Retry only the write.
                store("daily", pending)
                pending = None
        except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as error:
            print("日次取得を完了できませんでした。", type(error).__name__, flush=True)
        time.sleep(60)


def api(command, payload):
    if command == "destination":
        return {"host": destination().netloc}
    if command == "draft":
        return draft(payload)
    if command == "collect":
        return collect(payload, store("load", {})["state"], lambda: True)
    if command == "version":
        return store("version", {})
    if command == "preview":
        return preview(payload["url"])
    if command == "summarize":
        return summarize(payload["text"])
    if command == "research":
        return investigate(payload)
    if command == "search":
        return {"results": search(payload["query"], payload["site"])}
    if command in ("load", "save", "history"):
        return store(command, payload)
    raise ValueError("未対応の操作です。")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        # Request URLs and exception text must not enter logs.
        pass

    def reply(self, code, body, mime="application/json"):
        self.send_response(code)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Host") != HOST or self.path != "/":
            return self.reply(404, b'{}')
        page = PAGE.read_text().replace('data-mode="demo"', 'data-mode="live"', 1)
        self.reply(200, page.encode(), "text/html")

    def do_POST(self):
        if (self.headers.get("Host") != HOST or self.headers.get("Origin") != "http://" + HOST
                or self.headers.get("Content-Type") != "application/json"):
            return self.reply(403, b'{}')
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= LIMIT:
                raise ValueError("データ量が上限を超えました。")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("入力形式を確認してください。")
            result = api(self.path.removeprefix("/"), payload)
        except (json.JSONDecodeError, UnicodeError, TypeError, KeyError):
            result = {"error": "入力形式を確認してください。"}
        except ValueError as exc:
            result = {"error": str(exc)[:150]}
        except Exception:
            result = {"error": "処理に失敗しました。保存先と接続環境を確認してください。"}
        self.reply(200, json.dumps(result, ensure_ascii=False).encode())


if __name__ == "__main__":
    os.umask(0o077)
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    print(f"http://{HOST}/")
    server = ThreadingHTTPServer(ADDRESS, Handler)
    Thread(target=schedule, daemon=True).start()
    server.serve_forever()
