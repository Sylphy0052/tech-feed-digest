"""Server-owned consent, scheduled work and saved digests in the feed database."""
from collections import Counter
from contextlib import contextmanager
from datetime import date, timedelta
from hashlib import sha256
import json
import sqlite3
from uuid import uuid4

from periods import article_day
from reader import stamp

CONSENT = "claude-public-v1"
CHANGED = "対象または設定が変わりました。再読み込みしてください。"


def ready(item):
    return bool(item.get("summary", "").strip()) and not item.get("summaryFailed") and not item.get("summaryHold")


def protect_source(item, previous):
    """A browser save cannot certify a pasted or edited summary as public."""
    item.pop("publicSummary", None)
    if previous and previous.get("publicSummary") and all(
            item.get(k) == previous.get(k) for k in ("url", "text", "summary", "summaryFailed")):
        item["publicSummary"] = True


def slot(day, basis, scope):
    if (date.fromisoformat(day).isoformat() != day or basis not in ("acquired", "posted")
            or scope not in ("all", "public")):
        raise ValueError("対象日と範囲を確認してください。")
    return f"{day}/{basis}/{scope}"


def inputs(items, name):
    day, basis, scope = name.split("/")
    chosen, excluded = {}, Counter()
    for item in items:
        if item.get("members") or (basis == "acquired" and not item.get("date")) or article_day(item, basis) != day:
            continue
        if not ready(item):
            reason = "要約失敗" if item.get("summaryFailed") else "未要約"
            reason = {"limit": "上限で保留", "updated": "本文更新後、上限で保留",
                      "interrupted": "中断で未要約"}.get(item.get("summaryHold"), reason)
            excluded[reason if item.get("text", "").strip() else "入力不足"] += 1
        elif scope == "public" and not item.get("publicSummary"):
            excluded["公開由来を確認できない"] += 1
        else:
            chosen[item["key"]] = item["summary"]
    return chosen, excluded


def signature(chosen):
    return {key: sha256(summary.encode()).hexdigest() for key, summary in chosen.items()}


def read(db):
    db.execute("CREATE TABLE IF NOT EXISTS digests (id INTEGER PRIMARY KEY, body TEXT)")
    row = db.execute("SELECT body FROM digests WHERE id=1").fetchone()
    return json.loads(row[0]) if row else dict(records={}, consent=None)


def write(db, book):
    db.execute("REPLACE INTO digests VALUES (1,?)", (json.dumps(book, ensure_ascii=False),))


@contextmanager
def transaction(path):
    with sqlite3.connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        book = read(db)
        previous = json.dumps(book)
        yield db, book
        if previous != json.dumps(book):
            write(db, book)


def snapshot(book):
    return dict(enabled=book.get("policy") == CONSENT and bool(book["consent"]),
                records={name: {k: v for k, v in row.items() if k not in ("run", "pending", "inputs")}
                         | {"keys": list(row.get("inputs", {}))}
                         for name, row in book["records"].items()})


def cancel(row, message):
    row.pop("run", None)
    row.pop("pending", None)
    row["status"] = message


def reconcile(book, state):
    """Invalidate affected results and in-flight requests in the same feed write."""
    items = {x["key"]: x for x in state["items"]}
    for name, row in book["records"].items():
        if "inputs" in row:
            selected, _ = inputs((items[k] for k in row["inputs"] if k in items), name)
            if signature(selected) != row["inputs"]:
                for key in ("inputs", "summary", "created", "excluded", "id"):
                    row.pop(key, None)
                row["status"] = "元記事が変わったため削除しました"
        if "run" in row and signature(inputs(state["items"], name)[0]) != row["pending"]:
            cancel(row, "対象が変わったため中断しました")


def queue(book, state, today, result):
    day = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    name = slot(day, "posted", "public")
    row = book["records"].setdefault(name, {})
    if row.get("scheduled"):
        return
    row["scheduled"] = today
    reports = result.get("sites", {})
    problems = result.get("calendar", {}).get("problems", {})
    if result.get("stopReason") or any(r.get("outcome") == "中断" for r in reports.values()):
        row["status"] = "日次取得が中断したため見送りました" + ("（" + result["stopReason"] + "）" if result.get("stopReason") else "")
    elif not any(r["success"] for r in reports.values()):
        row["status"] = "全取得元で失敗したため見送りました"
    else:
        row["partial"] = bool(problems)
        chosen, excluded = inputs(state["items"], name)
        if not chosen:
            row.update(status="対象なし", excluded=excluded)
        elif signature(chosen) == row.get("inputs"):
            row["status"] = "同じ内容で作成済みです"
        elif "run" not in row:
            row["waiting"] = True
            row["status"] = "作成待ち"


def sync(db, state, command, payload):
    book = read(db)
    choice = payload.get("digestConsent") if command == "save" else None
    if not state.get("settings", {}).get("daily") or choice is False or book.get("policy") != CONSENT:
        book["consent"] = None
    if choice == CONSENT and state["settings"].get("daily") and not book["consent"]:
        book.update(policy=CONSENT, consent=uuid4().hex)
    if not book["consent"]:
        for row in book["records"].values():
            if row.pop("waiting", False) or (row.get("run") and row["auto"]):
                cancel(row, "自動作成を停止しました")
    reconcile(book, state)
    if (command == "daily" and payload.get("today") and book["consent"]
            and payload.get("consent") == book["consent"]):
        queue(book, state, payload["today"], payload["result"])
    write(db, book)


def remove(path, payload):
    name = slot(payload["date"], payload["basis"], payload["scope"])
    with transaction(path) as (_, book):
        row = book["records"].get(name)
        if not row or not row.get("id") or row["id"] != payload["id"]:
            raise ValueError(CHANGED)
        # Retain only the scheduling marker so a deleted result cannot reappear.
        row.clear()
        row.update(status="削除しました", scheduled=True)
        return snapshot(book)


def waiting(path, today, *, restart=False):
    with transaction(path) as (_, book):
        for name, row in book["records"].items():
            if restart and "run" in row:
                cancel(row, "作成が中断しました。再試行には確認が必要です")
            if row.get("waiting"):
                if row["scheduled"] == today and book["consent"] and book["policy"] == CONSENT:
                    return name
                row.pop("waiting")
                row["status"] = "作成を見送りました"
    return None


def create(path, name, generate, manual=None):
    """Persist a claim before invoking Claude. Never hold a DB lock during inference."""
    run = uuid4().hex
    with transaction(path) as (db, book):
        row = book["records"].setdefault(name, {})
        version, body = db.execute("SELECT version,body FROM feed WHERE id=1").fetchone()
        chosen, excluded = inputs(json.loads(body)["items"], name)
        if "run" in row:
            raise ValueError("作成中です。")
        if manual is not None:
            if (version != manual["version"] or list(chosen) != manual["keys"] or not chosen
                    or row.get("id") != manual.get("previous")):
                raise ValueError(CHANGED)
            # A confirmed manual attempt supersedes the unsent scheduled job.
            row.pop("waiting", None)
        else:
            if not row.pop("waiting", False) or not book["consent"] or book["policy"] != CONSENT:
                return
            if not chosen or signature(chosen) == row.get("inputs"):
                row["status"] = "対象なし" if not chosen else "同じ内容で作成済みです"
                return
        row.update(run=run, pending=signature(chosen), auto=manual is None, status="作成中")

    def check(current):
        if current["records"].get(name, {}).get("run") != run:
            raise ValueError(CHANGED)

    def before_send():
        with sqlite3.connect(path) as db:
            check(read(db))

    try:
        summary = generate(list(chosen.values()), before_send)
        with transaction(path) as (_, book):
            check(book)
            row = book["records"][name]
            row.update(summary=summary, inputs=row["pending"], excluded=excluded, created=stamp(), id=run)
            cancel(row, "")
            return snapshot(book)
    except Exception as exc:  # Release the claim even on an unexpected CLI failure, then propagate.
        with transaction(path) as (_, book):
            row = book["records"][name]
            if row.get("run") == run:
                message = "ダイジェストを作成できませんでした。手動で再試行してください。"
                if isinstance(exc, (OSError, sqlite3.Error)):
                    message = "作成結果を保存できませんでした"
                cancel(row, str(exc)[:150] if isinstance(exc, ValueError) else message)
        raise
