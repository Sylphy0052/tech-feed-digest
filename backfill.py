"""Bounded Qiita history pass after a scheduled collection."""
from time import monotonic
from urllib.parse import quote, urlsplit

from collect import identify, known_keys
from discovery import UsageLimitError, summarize
from feeds import article_url, qiita_items_page, subscriptions
from reader import RateLimited, preview, stamp


DAILY_LIMIT = 5
PAGE_SIZE = 100


def candidates(encoded_tag, cursor, first, known):
    # Keep the rest of this page stable even when new posts change page boundaries.
    urls = cursor.get("pending", [])
    next_page = cursor.get("page", first)
    if not urls:
        page = next_page
        rows = qiita_items_page(encoded_tag, page, PAGE_SIZE)
        urls = [row["url"] for row in rows]
        next_page = page + 1 if len(rows) == PAGE_SIZE and page < 100 else first
    pending = {}
    for url in urls:
        link = article_url("Qiita", url)
        if link and identify(link) not in known:
            pending.setdefault(identify(link), link)
    cursor["page"] = next_page
    cursor["pending"] = list(pending.values())
    return cursor["pending"]


def collect_past(state, settings, result, current, deleted, progress):
    if (settings.get("backfill") is not True or settings.get("expanded") is not True
            or "Qiita" not in settings["sites"] or result["stopReason"]):
        return
    tags = {f["name"]: f["limit"] for f in settings.get("feeds", []) if f["kind"] == "qiitaTags"}
    if not tags or not current():
        return
    try:
        subscriptions(settings, "Qiita")
    except ValueError:
        # The regular pass already reported the invalid subscription.
        return
    previous = state.get("qiitaHistory", {})
    order = list(tags)
    last = previous.get("lastTag")
    tag = order[(order.index(last) + 1) % len(order)] if last in tags else order[0]
    cursors = {name: dict(previous.get("cursors", {}).get(name, {})) for name in tags}
    cursor = cursors[tag]
    label = f"Qiita 過去記事「{tag}」"
    result["qiitaHistory"] = dict(lastTag=tag, cursors=cursors)
    encoded_tag = quote(tag, safe="")
    if f"https://qiita.com/tags/{encoded_tag}/feed" in result.get("failedFeeds", []):
        result["message"] += f" / {label} 通常の一覧取得に失敗したため次の巡回まで保留しました。"
        return
    known = known_keys(state)
    known.update(item["key"] for item in result["items"])
    started = monotonic()
    count = fetched = 0
    errors = []

    def notify(stage):
        progress(dict(site=label, index=1, total=1, stage=stage, started=started,
                      fetched=fetched, summaries=count))

    # Only a full-size regular subscription covers the entire first API page.
    first_history_page = 2 if tags[tag] == PAGE_SIZE else 1
    notify("取得中")
    try:
        pending = candidates(encoded_tag, cursor, first_history_page, known)
    except ValueError as exc:
        errors.append(f"一覧取得失敗（{exc}）")
        pending = []
    retried = set(cursor.get("retry", []))

    def defer(url):
        # A permanently unreadable article must not block the next page.
        pending.remove(url)
        if url not in retried:
            pending.append(url)
            retried.add(url)

    for url in pending[:DAILY_LIMIT]:
        if not current():
            return
        if deleted(url):
            pending.remove(url)
            continue
        notify("取得中")
        try:
            page = preview(url)
            if article_url("Qiita", page["url"]) != url or not page["text"].strip():
                raise ValueError("記事のURLまたは本文を確認できませんでした。")
        except ValueError as exc:
            errors.append(f"本文取得失敗（{exc}）")
            if isinstance(exc, RateLimited):
                break
            defer(url)
            continue
        fetched += 1
        if not current():
            return
        text = (page["title"] + " " + page["text"]).lower()
        if deleted(url) or any(t in text for t in settings["exclude"]):
            pending.remove(url)
            continue
        notify("要約中")
        try:
            page.update(summarize(page["text"]))
        except UsageLimitError as exc:
            result["stopReason"] = str(exc)
            errors.append(str(exc))
            break
        except ValueError as exc:
            errors.append(f"要約失敗（{exc}）")
            defer(url)
            continue
        date, clock = stamp().split()
        page.update(key=identify(url), s="Qiita", user=urlsplit(url).path.split("/")[1],
                    date=date, time=clock, history=[], saved=[], star=False, sources=[label],
                    summaryFailed=False, excerpt=not page["fullText"])
        result["items"].append(page)
        pending.remove(url)
        count += 1

    cursor["retry"] = [url for url in pending if url in retried]
    result["stamp"] = stamp()
    details = f"{label} 追加{count}件・候補残り{len(pending)}件"
    result["message"] = "通常取得 " + result["message"] + " / " + "　".join([details, *errors])
