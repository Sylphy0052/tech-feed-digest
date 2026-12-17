"""Collect subscribed feeds or public search results, then summarize changed articles."""
import hashlib
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

from discovery import (OFFICIAL, QUERY_LIMIT, SITES, SUMMARY_LIMIT, UsageLimitError,
                       article_path, search, summarize)
from feeds import feed_pages, subscriptions
from reader import preview

JST = timezone(timedelta(hours=9))


def stamp():
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M")


def legacy_key(url):
    target = urlsplit(url)
    name = (target.hostname or "").removeprefix("www.")
    patterns = {"qiita.com": ("Qiita", r"/items/([a-zA-Z0-9_-]+)"),
                "x.com": ("X", r"/status/(\d+)"),
                "twitter.com": ("X", r"/status/(\d+)")}
    query = urlencode([(k, v) for k, v in parse_qsl(target.query, keep_blank_values=True)
                       if not k.startswith("utm_") and k not in ("s", "t", "ref")])
    key = urlunsplit((target.scheme, target.netloc, target.path.rstrip("/"), query, ""))
    if name == "zenn.dev" and "/articles/" in target.path:
        key = "Zenn/" + target.path.rstrip("/")
    if name in patterns:
        site, pattern = patterns[name]
        match = re.search(pattern, target.path)
        if match:
            key = site + "/" + match.group(1)
    return hashlib.sha256(key.encode()).hexdigest()


def official_url(url):
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    for site in OFFICIAL:
        if SITES[site] == host:
            path = article_path(url, site)
            if path:
                return "https://" + host + path
    return ""


def identify(url):
    return legacy_key(official_url(url) or url)


def known_keys(state):
    keys = set(state["removed"])
    for item in state["items"]:
        keys.add(item["key"])
        if item.get("url"):
            keys.add(identify(item["url"]))
    return keys


def seen_before(url, seen):
    if legacy_key(url) in seen:
        return True
    canonical = official_url(url)
    if not canonical:
        return False
    # Old deletions kept only the hash. Check recoverable spellings without
    # rewriting stored IDs or guessing arbitrary query parameters.
    target = urlsplit(canonical)
    for path in {target.path, urlsplit(url).path}:
        for prefix in ("https://", "https://www.", "http://", "http://www."):
            if legacy_key(prefix + target.hostname + path) in seen:
                return True
    return False


ARTICLE_PATHS = {"Qiita": "/items/", "Zenn": "/articles/", "X": "/status/"}


def publication(page, site):
    posted = page.get("posted", "")
    if not posted and site == "DeepSeek":
        match = re.search(r"/news/news(\d{6})/?$", urlsplit(page["url"]).path)
        if match:
            try:
                posted = datetime.strptime("20" + match[1], "%Y%m%d").date().isoformat()
            except ValueError:
                pass
    return posted if posted <= stamp()[:10] else ""


def candidates(site, query, seen, failures, current):
    try:
        hits = search(query, site)
    except UsageLimitError:
        raise
    except ValueError as exc:
        failures["検索", str(exc)] += 1
        return ()
    # Report search limits before iterating over the lazy page fetches.
    return article_pages(site, hits, seen, failures, current)


def article_pages(site, hits, seen, failures, current):
    pending = {}
    visited = set()
    resolved = set()
    for item in hits:
        if failures.total() >= 3:
            break
        url = item["url"]
        if site in OFFICIAL:
            if not article_path(url, site):
                continue
        elif ARTICLE_PATHS[site] not in urlsplit(url).path:
            continue
        if seen_before(url, seen) or identify(url) in visited:
            continue
        if not current():
            return
        visited.add(identify(url))
        try:
            page = preview(url)
        except ValueError as exc:
            failures["本文取得", str(exc)] += 1
            if "429" in str(exc):
                break
            continue
        target = page["url"]
        if site in OFFICIAL and not article_path(target, site):
            failures["本文取得", "転送先が対象の公式記事ではありません。"] += 1
            continue
        key = identify(target)
        if seen_before(target, seen) or key in resolved:
            continue
        resolved.add(key)
        visited.add(key)
        page["key"] = key
        if site not in OFFICIAL:
            yield page
            continue
        page["posted"] = publication(page, site)
        pending[key] = page
    yield from sorted(pending.values(), key=lambda p: p["posted"], reverse=True)


def failure_report(failures):
    return "、".join(f"{step}失敗{n}件（{reason}）" for (step, reason), n in failures.items())


def fresh_articles(site, query, state):
    failures = Counter()
    pages = candidates(site, query, known_keys(state), failures, lambda: True)
    results = [{k: p[k] for k in ("title", "url", "key", "posted")} for p in pages]
    return {"results": results, "failure": failure_report(failures)}


def revision(item):
    return (item.get("text"), item.get("fullText"), item.get("summary"))


def update_kind(old, page):
    # Before explicit excerpt tracking, URL imports marked even full articles
    # as fullText=False. Never replace ambiguous legacy text with an excerpt.
    if not page["fullText"] and not old.get("excerpt"):
        return "same"
    if page["fullText"] and old.get("fullText") is False and (old.get("excerpt") or old.get("saved")):
        return "summarize"
    if page["text"][:SUMMARY_LIMIT] != old.get("text", "")[:SUMMARY_LIMIT]:
        return "summarize"
    if page["text"] != old.get("text"):
        return "text"
    return "same"


def collect(settings, state, current, deleted=None):
    terms = settings["terms"][:8]
    while terms and len(" OR ".join(terms)) > QUERY_LIMIT:
        terms.pop()
    removed = set(state["removed"])
    existing = {identify(x["url"]): x for x in state["items"] if x.get("url")}
    processed = set()
    added, changes, messages = [], [], []
    stop_reason = None
    if len(terms) < len(settings["terms"]):
        messages.append(f"検索文字数の上限により先頭{len(terms)}語を使用しました。")
    for site in settings["sites"]:
        count = updated = duplicates = 0
        failures = Counter()
        if not current():
            return None
        try:
            targets = subscriptions(settings, site)
        except ValueError as exc:
            messages.append(f"{site} 設定失敗1件（{exc}）")
            continue
        if targets:
            pages = feed_pages(site, targets, identify, removed, failures, current)
        elif terms:
            try:
                pages = candidates(site, " OR ".join(terms), removed, failures, current)
            except UsageLimitError as exc:
                stop_reason = str(exc)
                messages.append(f"{site} 検索失敗1件（{stop_reason}）")
                break
        else:
            messages.append(f"{site} 検索語なしのため検索しませんでした。")
            continue
        for page in pages:
            key = page["key"]
            if key in processed:
                continue
            old = existing.get(key)
            if not old and not targets and count >= 2:
                continue
            body = (page["title"] + " " + page["text"]).lower()
            if any(t in body for t in settings["exclude"]):
                continue
            if not current():
                return None
            if deleted and deleted(page["url"]):
                continue
            processed.add(key)
            if old:
                sources = page.get("sources", [])
                kind = update_kind(old, page)
                if kind == "text":
                    changes.append(dict(key=old["key"], before=revision(old), text=page["text"], sources=sources))
                    updated += 1
                    continue
                if kind == "same":
                    duplicates += 1
                    if sources:
                        changes.append(dict(key=old["key"], sources=sources))
                    continue
            page.update(s=site, summary="", tags=[], summaryFailed=False, excerpt=not page["fullText"])
            try:
                page.update(summarize(page["text"]))
            except ValueError as exc:
                failures["要約", str(exc)] += 1
                page["summaryFailed"] = True
                if isinstance(exc, UsageLimitError):
                    stop_reason = str(exc)
            if old:
                changes.append(dict(key=old["key"], before=revision(old), page=page, sources=sources))
                updated += 1
            else:
                date, clock = stamp().split()
                page.update(date=date, time=clock, history=[], saved=[], star=False)
                page.setdefault("user", "")
                added.append(page)
                count += 1
            if stop_reason:
                break
        status = failure_report(failures) or "失敗0件"
        messages.append(f"{site} 新規{count}件・更新{updated}件・重複{duplicates}件・{status}")
        if stop_reason:
            break
    return {"items": added, "changes": changes, "message": " / ".join(messages),
            "stamp": stamp(), "stopReason": stop_reason}
