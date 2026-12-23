"""Single-user loopback server. Launch with python3 app.py."""
import cli_usage
import digests
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta
from threading import Lock, Thread
from backfill import collect_past
from collect import (collect, fresh_articles, identify, known_keys, preview_note, publication, revision,
                     seen_before, summarize_ranked, validate_frequency)
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from discovery import (ARTICLE_SITES, OFFICIAL, SITES, ResearchTimeout, UsageLimitError, article_path, daily_digest,
                       investigate, search, summarize)
from feeds import NOT_HOURLY, SOURCES
from reader import JST, prefer_posted, preview
from reading import KINDS, reading_ranks, validate_reading
from retry_articles import missing_rss, recover_rss, retry_articles
from notebook import destination, draft
from library import answer
from periods import article_day, collection_period, previous_collections

ADDRESS = ("127.0.0.1", 8765)
HOST = "%s:%d" % ADDRESS
PAGE = Path(__file__).parent / "docs" / "demo.html"
HOME = Path.home() / ".local/share/tech-feed-digest"
LIMIT = 32 * 1024 * 1024
STAR_DAYS = 60
COLLECTION_LOCK = Lock()
DIGEST_LOCK = Lock()
ANSWER_LOCK = Lock()
PROGRESS_LOCK = Lock()
_active_collection = None
_pending_collection = None
_schedule_cache = (None, None)


def publish_progress(snapshot):
    global _active_collection
    with PROGRESS_LOCK:
        _active_collection = snapshot


def collection_status(payload):
    global _schedule_cache
    with PROGRESS_LOCK:
        active = _active_collection
    if active:
        active = dict(active, seconds=int(time.monotonic() - active["started"]))
    response = dict(active=active)
    if "version" not in payload:
        return response
    if "usageDay" in payload:
        response["usage"] = cli_usage.snapshot(payload["usageDay"])
    # The open dialog polls frequently. Keep only scheduling inputs between writes.
    version = store("version", {})["version"]
    key, inputs = _schedule_cache
    if key != (HOME, version) or version != payload["version"]:
        saved = store("load", {})
        state = saved["state"] or {}
        inputs = {k: state[k] for k in ("settings", "lastDaily", "lastFeedCheck") if k in state}
        _schedule_cache = (HOME, saved["version"]), inputs
        if saved["version"] != payload["version"]:
            response.update(version=saved["version"], sites=state.get("siteStatus", {}),
                            runs=state.get("runs", []), dailyHistory=state.get("dailyHistory", []))
    if active or COLLECTION_LOCK.locked():
        response["schedule"] = dict(state="running")
    else:
        response["schedule"] = next_collection(inputs, time.time())
    return response


def append_history(state, item, entry):
    # Re-read the target under the write lock. Other tabs may have deleted it.
    item.pop("publicSummary", None)
    removed = set(state["removed"])
    if item["key"] in removed or removed.intersection(item.get("members", [])):
        raise ValueError("削除済みの項目には調査結果を追加できません。")
    target = next((x for x in state["items"] if x["key"] == item["key"]), None)
    if target is None:
        item["history"] = []
        state["items"].insert(0, item)
        target = item
    target["history"].append(entry)


def apply_articles(state, result):
    items = {x["key"]: x for x in state["items"]}
    updated = 0
    for change in result.get("changes", []):
        item = items.get(change["key"])
        if not item or item["key"] in state["removed"]:
            continue
        if change["sources"]:
            item["sources"] = list(dict.fromkeys(item.get("sources", []) + change["sources"]))
        if change.get("posted"):
            item["posted"] = prefer_posted(item.get("posted"), change["posted"])
        if revision(item) != change.get("before"):
            continue
        if "text" in change:
            item["text"] = change["text"]
            updated += 1
            continue
        page = change["page"]
        for field in ("text", "fullText", "excerpt", "summary", "summaryFailed", "title"):
            item[field] = page[field]
        if "summaryHold" in page:
            item["summaryHold"] = page["summaryHold"]
        else:
            item.pop("summaryHold", None)
        item["publicSummary"] = digests.ready(page)
        item["purposes"] = page.get("purposes", [])
        # The saved outline describes the old text. The reader can request a new one.
        item.pop("outline", None)
        item["tags"] = list(dict.fromkeys(item["tags"] + page["tags"])) if item["saved"] else page["tags"]
        updated += 1
    known = known_keys(state)
    additions = []
    for item in result["items"]:
        if not seen_before(item["url"], known):
            item["publicSummary"] = digests.ready(item)
            additions.append(item)
            known.add(item["key"])
    state["items"][:0] = additions
    return updated


def apply_collection(state, settings, today, result, immediate=False, hourly=False):
    saved = state["settings"] if immediate else state["settings"].get("daily")
    if saved != settings or (today and state.get("lastDaily") == today):
        return None
    updated = apply_articles(state, result)
    if result.get("articleFailures"):
        state.setdefault("articleFailures", {}).update(result["articleFailures"])
    for key in result.get("recovered", []):
        state.get("articleFailures", {}).pop(key, None)
    if result.get("undated"):
        state.setdefault("undated", {}).update(result["undated"])
    for key in result.get("dated", ()):
        state.get("undated", {}).pop(key, None)
    label = "定期実行" if today else ("手動・現在の条件" if immediate else "手動・定期条件")
    if hourly:
        label = "フィード新着確認"
    if (today or hourly) and settings.get("expanded") is True and hourly_sites(settings):
        state["lastFeedCheck"] = time.time()
    report = {"stamp": result["stamp"], "message": label + "　" + result["message"]}
    if "calendar" in result:
        history = previous_collections(state)
        record = result["calendar"]
        if not hourly:
            # A single entry covers a whole range. Newest matching entry wins.
            history = [r for r in history if r["clock"] != record["clock"]
                       or r["first"] < record["first"] or r["last"] > record["last"]]
            history.insert(0, dict(record, stamp=result["stamp"], kind=label))
        state["collectionHistory"] = history
        state.setdefault("trackedAfter", record["closed"])
    sites = state.setdefault("siteStatus", {})
    for site, latest in result.get("sites", {}).items():
        success = sites.get(site, {}).get("lastSuccess")
        if latest["success"]:
            success = latest["stamp"]
        sites[site] = dict(latest, lastSuccess=success)
    state["runs"] = [report] + state["runs"][:29]
    if today:
        state["lastDaily"] = today
        if "metrics" in result:
            entry = dict(day=today, clock=result["calendar"]["clock"], sites=result["metrics"])
            if result.get("rssMatches"):
                known, removed = known_keys(state), set(state["removed"])
                for site, urls in result["rssMatches"].items():
                    if urls is None:
                        entry["sites"][site]["rssCheck"] = None
                        continue
                    eligible = [url for url in urls if not seen_before(url, removed)]
                    missing = sum(not seen_before(url, known) for url in eligible)
                    entry["sites"][site]["rssCheck"] = dict(total=len(eligible), missing=missing)
            state["dailyHistory"] = [entry] + state.get("dailyHistory", [])[:29]
        if "qiitaHistory" in result:
            state["qiitaHistory"] = result["qiitaHistory"]
    return updated


def merge_changes(existing, state, discard):
    changes = {x["key"]: x for x in state["items"]}
    known = {x["key"] for x in existing}
    added = [x for x in changes.values() if x["key"] not in known]
    retained = [changes.get(x["key"], x) for x in existing if x["key"] not in discard]
    state["items"] = added + retained


def persist_vectors(state):
    return state.get("settings", {}).get("persistVectors") is True


def pending_articles(db, state):
    result = {"items": [], "changes": []}
    qiita_keys = {x["key"] for x in state["items"] if x.get("s") == "Qiita"}
    for is_update, body in db.execute("SELECT is_update, body FROM feed_pending ORDER BY rowid"):
        entry = json.loads(body)
        # A pre-upgrade checkpoint could use the creation time of a draft.
        if entry.pop("checkpointVersion", 1) == 1 and (entry.get("s") == "Qiita" or entry["key"] in qiita_keys):
            entry["posted"] = ""
        if is_update:
            # JSON converts the revision tuple to a list.
            if "before" in entry:
                entry["before"] = tuple(entry["before"])
            result["changes"].append(entry)
        else:
            result["items"].append(entry)
    return result


def recover_articles(db, state):
    result = pending_articles(db, state)
    for entry in result["items"] + result["changes"]:
        page = entry.get("page", entry)
        if page.pop("queueRow", None) is not None:
            page["summaryHold"] = "interrupted"
        page.pop("summaryStop", None)
    apply_articles(state, result)
    db.execute("DELETE FROM feed_pending")
    db.execute("DELETE FROM daily_plan")


def collection_inputs(settings):
    return {k: v for k, v in (settings or {}).items() if k != "summaryLimit"}


def stage_daily(db, day, result, checked_version):
    # The plan and all its inputs are committed together before the first CLI call.
    version, = db.execute("SELECT version FROM feed WHERE id=1").fetchone()
    if version != checked_version:
        raise ValueError("保存内容が変わりました。日次取得をやり直します。")
    metadata = {k: v for k, v in result.items() if k not in ("items", "changes")}
    db.execute("INSERT INTO daily_plan VALUES (1, ?, ?, 0)", (day, json.dumps(metadata, ensure_ascii=False)))
    db.execute("DELETE FROM feed_pending")
    for field in ("items", "changes"):
        for entry in result[field]:
            write_pending(db, entry, field == "changes")


def save_pending(db, settings, entry, is_update, checked_version, reserve_day=None):
    # Only reload the whole feed if another writer committed during the network call.
    version, = db.execute("SELECT version FROM feed WHERE id=1").fetchone()
    if version != checked_version:
        state = json.loads(db.execute("SELECT body FROM feed WHERE id=1").fetchone()[0])
        latest = state["settings"].get("daily")
        if latest != settings and (reserve_day or collection_inputs(latest) != collection_inputs(settings)):
            raise ValueError("定期設定が変更されました。")
        if entry["key"] in state["removed"]:
            return
        if is_update and not any(item["key"] == entry["key"] for item in state["items"]):
            return
    if reserve_day:
        # Reserve before sending. An interrupted answer must not free a slot on restart.
        row = db.execute("UPDATE daily_plan SET used=used+1 WHERE day=? AND (? IS NULL OR used<?)",
                         (reserve_day, settings.get("summaryLimit"), settings.get("summaryLimit")))
        if not row.rowcount:
            return False
    write_pending(db, entry, is_update)
    return True


def write_pending(db, entry, is_update):
    entry = dict(entry, checkpointVersion=2)
    db.execute("INSERT INTO feed_pending VALUES (?,?,?) "
               "ON CONFLICT(key) DO UPDATE SET body=excluded.body, is_update=excluded.is_update",
               (entry["key"], is_update, json.dumps(entry, ensure_ascii=False)))


def discard_pending(db, previous, state):
    old = previous.get("settings", {}).get("daily")
    new = state.get("settings", {}).get("daily")
    if collection_inputs(old) != collection_inputs(new):
        db.execute("DELETE FROM daily_plan")
        db.execute("DELETE FROM feed_pending")
        return
    removed = set(state.get("removed", [])) - set(previous.get("removed", []))
    retained = {item["key"] for item in state["items"]}
    for item in previous["items"]:
        if item["key"] not in retained:
            removed.add(item["key"])
            if item.get("url"):
                removed.add(identify(item["url"]))
    db.executemany("DELETE FROM feed_pending WHERE key=?", ((key,) for key in removed))


def save_stars(db, rows):
    """Keep daily counts so that growth can be calculated later. The browser never receives them."""
    today = datetime.now(JST).date()
    db.execute("CREATE TABLE IF NOT EXISTS repo_stars (repo_id INTEGER, day TEXT, name TEXT NOT NULL, "
               "stars INTEGER NOT NULL, PRIMARY KEY (repo_id, day)) WITHOUT ROWID")
    db.executemany("REPLACE INTO repo_stars VALUES (?,?,?,?)",
                   [(row["id"], today.isoformat(), row["name"], row["stars"]) for row in rows])
    db.execute("DELETE FROM repo_stars WHERE day<=?", ((today - timedelta(days=STAR_DAYS)).isoformat(),))


def save_guides(db, delta):
    """Update the recorded page lists, in the same transaction that saves the guides."""
    db.execute("CREATE TABLE IF NOT EXISTS guide_pages (list TEXT PRIMARY KEY, body TEXT NOT NULL)")
    for url, change in delta.items():
        row = db.execute("SELECT body FROM guide_pages WHERE list=?", (url,)).fetchone()
        record = json.loads(row[0]) if row else {"pages": [], "count": 0}
        record["pages"] = sorted(set(record["pages"]).union(change["add"]))
        record["count"] = change.get("count", record["count"])
        record["smaller"] = change.get("smaller")
        pending = {**record.get("pending", {}), **change.get("pending", {})}
        record["pending"] = {page: failure for page, failure in pending.items() if page not in record["pages"]}
        db.execute("REPLACE INTO guide_pages VALUES (?,?)", (url, json.dumps(record)))


def load_guides(db):
    db.execute("CREATE TABLE IF NOT EXISTS guide_pages (list TEXT PRIMARY KEY, body TEXT NOT NULL)")
    return {url: json.loads(body) for url, body in db.execute("SELECT list, body FROM guide_pages")}


def store(command, payload):
    with sqlite3.connect(HOME / "feed.sqlite") as db:
        db.execute("CREATE TABLE IF NOT EXISTS feed (id INTEGER PRIMARY KEY, version INTEGER, body TEXT)")
        if command in ("save", "retry", "history", "daily", "manual", "checkpoint", "recover", "stage"):
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS feed_pending "
                       "(key TEXT PRIMARY KEY, is_update INTEGER NOT NULL, body TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS daily_plan "
                       "(id INTEGER PRIMARY KEY, day TEXT NOT NULL, metadata TEXT NOT NULL, used INTEGER NOT NULL)")
        if command == "load_guides":
            return load_guides(db)
        if command == "stars":
            return save_stars(db, payload)
        if command == "stage":
            return stage_daily(db, **payload)
        if command == "version":
            row = db.execute("SELECT version FROM feed WHERE id=1").fetchone()
            return {"version": row[0] if row else 0}
        if command == "checkpoint":
            return save_pending(db, **payload)
        if command == "recover":
            plan = db.execute("SELECT day FROM daily_plan WHERE id=1").fetchone()
            if plan and plan[0] == datetime.now(JST).date().isoformat():
                return
            if not plan and not db.execute("SELECT 1 FROM feed_pending LIMIT 1").fetchone():
                return
        row = db.execute("SELECT version, body FROM feed WHERE id=1").fetchone()
        version, body = row or (0, "null")
        if command == "load":
            return dict(version=version, state=json.loads(body))
        invalidate_passages = False
        if command == "recover":
            state = json.loads(body)
            recover_articles(db, state)
        elif command == "history":
            state = json.loads(body) if row else dict(items=[], removed=[], runs=[], settings=payload["settings"])
            append_history(state, payload["item"], payload["entry"])
        elif command in ("daily", "manual"):
            state = json.loads(body)
            before = len(state["items"])
            updated = apply_collection(state, **{k: v for k, v in payload.items() if k != "consent"})
            if updated is not None:
                save_guides(db, payload["result"].get("guides", {}))
            if command == "daily" and updated is not None:
                db.execute("DELETE FROM feed_pending")
                db.execute("DELETE FROM daily_plan")
            if updated is None:
                if command == "manual":
                    raise ValueError("設定が変更されたため調査結果を保存しませんでした。")
                return
        else:
            if payload.get("version") != version:
                raise ValueError("別の画面で変更されています。再読み込みしてください。")
            state = payload.get("state")
            if not isinstance(state, dict) or not isinstance(state.get("items"), list):
                raise ValueError("保存形式が不正です。")
            previous = json.loads(body) if row else {"items": []}
            # Retry targets and daily results are owned by the scheduler/collector.
            if command == "save":
                daily = state.get("settings", {}).get("daily") or {}
                validate_frequency(daily)
                if "summaryLimit" in daily:
                    limit = daily["summaryLimit"]
                    if type(limit) is not int or not 0 <= limit < 2**53:
                        raise ValueError("自動要約の上限は0以上の整数で指定してください。")
                if "reading" in state:
                    validate_reading(state["reading"])
                changed = state["items"]
                prior = {x["key"]: x for x in previous["items"]}
                for item in state["items"]:
                    digests.protect_source(item, prior.get(item["key"]))
                for field in ("articleFailures", "dailyHistory"):
                    state.pop(field, None)
                    if previous.get(field):
                        state[field] = previous[field]
            existing = previous["items"]
            if "discard" in payload:
                discard = set(payload["discard"])
                merge_changes(existing, state, discard)
                invalidate_passages = bool(discard)
            else:
                # A full replacement has no explicit list of deleted items.
                invalidate_passages = existing != state["items"]
            if persist_vectors(previous) and not persist_vectors(state):
                invalidate_passages = True
            discard_pending(db, previous, state)
        if state.get("articleFailures"):
            removed = set(state["removed"])
            state["articleFailures"] = {k: entry for k, entry in state["articleFailures"].items()
                                        if not seen_before(entry["url"], removed)}
        # An import, recovery or deletion can also resolve a previously undated candidate.
        if state.get("undated"):
            for key in known_keys(state).intersection(state["undated"]):
                del state["undated"][key]
        if invalidate_passages or persist_vectors(state):
            db.execute("CREATE TABLE IF NOT EXISTS passage_cache (key BLOB PRIMARY KEY, data BLOB) WITHOUT ROWID")
        if invalidate_passages:
            db.execute("DELETE FROM passage_cache")
        digests.sync(db, state, command, payload)
        db.execute("REPLACE INTO feed VALUES (1,?,?)", (version + 1, json.dumps(state, ensure_ascii=False)))
        if invalidate_passages:
            # Publish the new version before exposing a fresh cache.
            from hybrid import clear_passage_cache
            db.commit()
            clear_passage_cache()
        if command == "manual":
            return {"added": len(state["items"]) - before, "updated": updated,
                    "stopReason": payload["result"].get("stopReason")}
        if command == "history":
            return dict(version=version + 1, state=state)
        if command == "save" and state.get("reading"):
            # Release the writer lock before classifying the merged feed.
            db.commit()
            items = state["items"] if previous.get("reading") != state["reading"] else changed
            return dict(version=version + 1, readingRanks=reading_ranks(items, state["reading"]))
        return dict(version=version + 1)


def daily_terms(prefs):
    daily = prefs["daily"]
    if daily.get("publicTermsOnly") is True:
        return daily["terms"]
    # Old snapshots do not distinguish imported and public evidence.
    return [term for term in daily["terms"] if term in prefs.get("include", [])]


def collect_saved(state, settings, terms=None, *, hourly=False, scheduled=False, daily=None, selection=None,
                  check_updates=False):
    removed = set(state["removed"])
    checked_version = None

    def current():
        nonlocal checked_version
        snapshot = store("load", {})
        latest = snapshot["state"]
        removed.update(latest["removed"])
        saved = latest["settings"] if terms is not None else latest["settings"].get("daily")
        if saved != settings:
            return False
        checked_version = snapshot["version"]
        return True

    period = collection_period(state["settings"], daily=daily, hourly=hourly, selection=selection)
    query = dict(settings, terms=daily_terms(state["settings"]) if terms is None else terms)
    if hourly:
        query.update(sites=hourly_sites(settings), terms=[], expanded=False)

    def deleted(url):
        return seen_before(url, removed)

    def can_send(url):
        # A summary may have waited for a CLI slot. Keep the collector's
        # checked_version unchanged so each checkpoint still checks for edits.
        if deleted(url):
            return False
        if store("version", {})["version"] == checked_version:
            return True
        latest = store("load", {})["state"]
        return (latest["settings"].get("daily") == settings
                and not seen_before(url, set(latest["removed"])))

    def checkpoint(entry, is_update, *, reserve=False):
        if entry["key"] not in removed:
            return store("checkpoint", dict(settings=settings, entry=entry, is_update=is_update,
                                            checked_version=checked_version, reserve_day=daily if reserve else None))

    def record_stars(rows):
        # The counts are extra data. Failing to save them must not stop the collection.
        try:
            store("stars", rows)
        except sqlite3.Error as exc:
            raise ValueError(f"星の数を保存できませんでした（{exc}）。") from exc

    result = None
    used = 0
    if scheduled and daily:
        with sqlite3.connect(HOME / "feed.sqlite") as db:
            plan = db.execute("SELECT metadata, used FROM daily_plan WHERE day=?", (daily,)).fetchone()
            if plan:
                result = json.loads(plan[0])
                result.update(pending_articles(db, state))
                used = plan[1]
    deferred = scheduled and bool(daily) and (result is not None or "summaryLimit" in settings)
    rss_matches = {} if scheduled and daily else None
    try:
        if result is None:
            result = collect(query, state, current, deleted, publish_progress, new_only=hourly, period=period,
                             check_updates=check_updates, defer_summaries=deferred,
                             checkpoint=checkpoint if scheduled else None,
                             can_send=can_send if scheduled else None, rss_matches=rss_matches,
                             record_search_groups=scheduled and bool(daily),
                             record_stars=record_stars, guides=None if hourly else store("load_guides", None))
            if result and rss_matches:
                result["rssMatches"] = rss_matches
            if result and deferred:
                store("stage", dict(day=daily, result=result, checked_version=checked_version))
        if result and deferred:
            if not current():
                return None
            remaining = max(0, settings["summaryLimit"] - used) if "summaryLimit" in settings else None
            summarize_ranked(result, state.get("reading", {}), remaining, checkpoint, can_send, publish_progress)
            if not current():
                return None
        if result and scheduled and not hourly and "Qiita" not in result["limitedSites"]:
            collect_past(state, settings, result, current, deleted, publish_progress, period)
        return result
    finally:
        publish_progress(None)


def feed_sites(settings):
    kinds = {feed["kind"] for feed in settings.get("feeds", [])}
    return [site for site in settings.get("sites", [])
            if (site == "note" and settings.get("noteTags"))
            or any(kind in kinds for kind, _, _ in SOURCES.get(site, ()))]


def hourly_sites(settings):
    # Popular repositories and papers are searched once a day, not on hourly checks.
    return feed_sites(dict(settings, feeds=[feed for feed in settings.get("feeds", [])
                                            if feed["kind"] not in NOT_HOURLY]))


def next_collection(state, now):
    prefs = state.get("settings", {})
    settings = prefs.get("daily")
    if not settings:
        return dict(state="disabled")
    feeds = feed_sites(settings)
    if not settings.get("sites") or not (feeds or daily_terms(prefs)):
        return dict(state="paused")

    current = datetime.fromtimestamp(now, JST)
    hour, minute = map(int, settings["time"].split(":"))
    daily = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if state.get("lastDaily") == current.date().isoformat():
        daily += timedelta(days=1)
    kind, due = "daily", daily.timestamp()
    # Daily takes priority on a tie and whenever both jobs are overdue.
    if now < due and settings.get("expanded") is True and hourly_sites(settings):
        last = state.get("lastFeedCheck")
        if not last:
            return dict(state="waiting", kind="feed", at=None)
        if last + 3600 < due:
            kind, due = "feed", last + 3600
    return dict(state="waiting" if now >= due else "scheduled", kind=kind,
                at=datetime.fromtimestamp(due, JST).strftime("%Y-%m-%d %H:%M"))


def due_settings():
    state = store("load", {})["state"] or {}
    plan = next_collection(state, time.time())
    if plan["state"] == "waiting":
        return state["settings"]["daily"], plan["at"][:10] if plan["kind"] == "daily" else None
    return None


def collect_due(settings, today):
    # A prior attempt may have failed mid-run without restarting the server.
    store("recover", {})
    # A manual run may have held the lock through the daily start time.
    if today is None:
        due = due_settings()
        if not due:
            return None
        settings, today = due
    state = store("load", {})["state"]
    if state["settings"].get("daily") != settings or (today and state.get("lastDaily") == today):
        return None
    hourly = today is None
    with sqlite3.connect(HOME / "feed.sqlite") as db:
        consent = digests.read(db)["consent"] if today else None
    result = collect_saved(state, settings, hourly=hourly, scheduled=True, daily=today)
    if result:
        return dict(settings=settings, today=today, result=result, hourly=hourly, consent=consent)
    return None


def flush_pending_collection():
    """Commit a finished scheduled run before any later collection under COLLECTION_LOCK."""
    global _pending_collection
    if _pending_collection:
        store("daily", _pending_collection)
        _pending_collection = None
        # Old counts expire even after every popular search has been removed. A failure here must not undo the daily save above.
        try:
            store("stars", [])
        except sqlite3.Error as error:
            print("古い星の数を削除できませんでした。", error, flush=True)


def start_digest(restart=False):
    path = HOME / "feed.sqlite"
    if not DIGEST_LOCK.acquire(blocking=False):
        return

    def work():
        try:
            digests.create(path, name, daily_digest)
        except Exception as error:  # Keep CLI details out of the worker traceback.
            print("日別ダイジェストの作成を中断しました。", type(error).__name__, flush=True)
        finally:
            DIGEST_LOCK.release()

    started = False
    try:
        name = digests.waiting(path, datetime.now(JST).date().isoformat(), restart=restart)
        if name:
            Thread(target=work, daemon=True).start()
            started = True
    finally:
        if not started:
            DIGEST_LOCK.release()


def schedule():
    """Run the daily job and optional feed checks while the server is running."""
    global _pending_collection
    starting = True
    while True:
        try:
            if starting:
                # Retry even before the scheduled time without blocking HTTP startup.
                with COLLECTION_LOCK:
                    store("recover", {})
                start_digest(restart=True)
                starting = False
            due = None if _pending_collection else due_settings()
            if _pending_collection or due:
                with COLLECTION_LOCK:
                    if due:
                        _pending_collection = collect_due(*due)
                    flush_pending_collection()
            start_digest()
        except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as error:
            message = "途中記録を復元できませんでした。" if starting else "定期取得を完了できませんでした。"
            print(message, type(error).__name__, flush=True)
        time.sleep(60)


def from_saved_data(command, payload):
    version = payload["version"]

    def check_version():
        if store("version", {})["version"] != version:
            raise ValueError("保存内容が変わりました。再読み込みしてからやり直してください。")

    check_version()
    state = store("load", {})["state"] or {"items": []}
    if command == "answer":
        cache_path = HOME / "feed.sqlite" if persist_vectors(state) else None
        result = answer(state, payload, check_version, cache_path=cache_path)
    else:
        # Tabs opened before the posting calendar confirmed acquisition dates.
        basis = payload.get("basis", "acquired")
        date_key = payload["date"]
        if not date_key:
            raise ValueError("日付を選択してください。")
        ready = [x for x in state["items"]
                 if not x.get("members") and article_day(x, basis) == date_key
                 and digests.ready(x)]
        if "keys" in payload and payload["keys"] != [x["key"] for x in ready]:
            raise ValueError("対象記事が一致しません。再読み込みしてからやり直してください。")
        result = {"summary": daily_digest([x["summary"] for x in ready], check_version)}
    check_version()
    return result


def api(command, payload):
    if command == "weekly-usage":
        return cli_usage.weekly(payload.get("day"))
    if command == "digest-delete":
        return digests.remove(HOME / "feed.sqlite", payload)
    if command == "digest-state":
        with sqlite3.connect(HOME / "feed.sqlite") as db:
            return digests.snapshot(digests.read(db))
    if command in ("digest", "digest-create", "answer"):
        lock = ANSWER_LOCK if command == "answer" else DIGEST_LOCK
        if not lock.acquire(blocking=False):
            raise ValueError("同じ処理を実行中です。")
        try:
            if command == "digest-create":
                name = digests.slot(payload["date"], payload["basis"], payload["scope"])
                return digests.create(HOME / "feed.sqlite", name, daily_digest, payload)
            return from_saved_data(command, payload)
        finally:
            lock.release()
    if command == "destination":
        return {"host": destination().netloc}
    if command == "draft":
        return draft(payload)
    if command == "collection-status":
        return collection_status(payload)
    if command in ("collect", "retry-articles", "rss-preview", "rss-recover"):
        if not COLLECTION_LOCK.acquire(blocking=False):
            raise ValueError("取得中です。完了後にもう一度実行してください。")
        try:
            if command != "rss-preview":
                flush_pending_collection()
            snapshot = store("load", {})
            state = snapshot["state"]
            if command in ("retry-articles", "rss-preview", "rss-recover"):
                version = snapshot["version"]
                if version != payload["version"] or not state:
                    raise ValueError("保存内容が変わりました。画面を再読み込みしてください。")

                def check_version():
                    if store("version", {})["version"] != version:
                        raise ValueError("保存内容が変わりました。画面を再読み込みしてください。")

                check_version()
                if command == "rss-preview":
                    return missing_rss(state, payload["day"], check_version)
                if command == "rss-recover":
                    result = recover_rss(state, payload["day"], payload.get("selection"), check_version)
                else:
                    result = retry_articles(state, payload["keys"], payload["day"], check_version)
                check_version()
                updated = apply_articles(state, result)
                for key in result["recovered"]:
                    state.get("articleFailures", {}).pop(key, None)
                    state.get("undated", {}).pop(key, None)
                if command == "retry-articles" or result["recovered"]:
                    store("retry", dict(version=version, state=state, discard=[]))
                report = dict(recovered=len(result["recovered"]), updated=updated, stopReason=result["stopReason"])
                if command == "rss-recover":
                    report["skipped"] = result["skipped"]
                return report
            immediate = "current" in payload
            check_updates = payload.get("checkUpdates") is True
            if not immediate and "daily" not in payload:
                return collect(payload, state, lambda: True,
                               check_updates=check_updates,
                               period=collection_period(state["settings"], selection=payload.get("period")))
            prefs = state and state["settings"]
            settings = prefs if immediate else prefs and prefs.get("daily")
            if not settings or settings != payload["current" if immediate else "daily"]:
                raise ValueError("取得設定が変わりました。再読み込みしてください。")
            result = collect_saved(state, settings, payload["terms"] if immediate else None,
                                   selection=payload.get("period"), check_updates=check_updates)
            if result is None:
                raise ValueError("設定が変更されたため調査を停止しました。")
            return store("manual", dict(settings=settings, today=None, result=result, immediate=immediate))
        finally:
            COLLECTION_LOCK.release()
    if command == "version":
        return store("version", {})
    if command == "preview":
        state = store("load", {})["state"]
        removed = set(state["removed"]) if state else set()
        # An older version may have saved one article twice. Deleting one copy must not hide the other.
        kept = {identify(item["url"]) for item in state["items"] if item.get("url")} if state else set()

        def is_deleted(url):
            return identify(url) not in kept and seen_before(url, removed)

        if is_deleted(payload["url"]):
            raise ValueError("この項目は削除済みです。")
        site = payload.get("site")
        page = preview_note(payload["url"]) if site == "note" else preview(payload["url"])
        if is_deleted(page["url"]):
            raise ValueError("この項目は削除済みです。")
        if site in OFFICIAL and not article_path(page["url"], site):
            raise ValueError("転送先が対象の公式記事ではありません。")
        if site in ARTICLE_SITES:
            page["posted"] = publication(page, site)
        page["key"] = identify(page["url"])
        return page
    if command == "summarize":
        def check_version():
            if payload.get("version") != store("version", {})["version"]:
                raise ValueError("保存内容が変わりました。再読み込みしてからやり直してください。")

        try:
            with cli_usage.source(payload.get("site")):
                return summarize(payload["text"], before_send=check_version, outline=payload.get("outline") is True)
        except UsageLimitError as exc:
            return {"failure": str(exc), "stopped": True}
        except ValueError as exc:
            check_version()
            return {"failure": str(exc)}
    if command == "research":
        with cli_usage.source(payload.get("site")):
            return investigate(payload)
    if command == "search":
        try:
            if payload["site"] in ARTICLE_SITES:
                state = store("load", {})["state"] or dict(items=[], removed=[])
                return fresh_articles(payload["site"], payload["query"], state)
            with cli_usage.source(payload["site"]):
                return {"results": search(payload["query"], payload["site"])}
        except UsageLimitError as exc:
            return {"results": [], "failure": str(exc), "stopped": True}
    if command in ("load", "save", "history"):
        result = store(command, payload)
        result["digests"] = api("digest-state", {})
        if command in ("load", "history"):
            result["readingKinds"] = KINDS
        # Keep original IDs for saved stars and topic references.
        if result.get("state"):
            state = result["state"]
            if state.get("reading"):
                result["readingRanks"] = reading_ranks(state["items"], state["reading"])
            state["collectionHistory"] = previous_collections(state)
            for item in state["items"]:
                if item.get("url"):
                    key = identify(item["url"])
                    if key != item["key"]:
                        item["articleKey"] = key
        return result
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
        except ResearchTimeout as exc:
            result = {"timedOut": True, "pages": exc.pages, "notice": exc.notice}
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
    cli_usage.initialize(HOME, SITES.keys() | SOURCES.keys())
    Thread(target=schedule, daemon=True).start()
    server.serve_forever()
