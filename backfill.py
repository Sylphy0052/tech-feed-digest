"""Bounded Qiita history pass after a scheduled collection."""
from time import monotonic
from urllib.parse import quote, urlsplit

from collect import article_failure, identify, known_keys
from discovery import UsageLimitError, summarize
from feeds import article_url, qiita_items_page, subscriptions
from periods import posting_day
from reader import RateLimited, posting_time, prefer_posted, preview, stamp


DAILY_LIMIT = 5
PAGE_SIZE = 100


def candidates(encoded_tag, cursor, known):
    # Keep the rest of this page stable even when new posts change page boundaries.
    urls = cursor.get("pending", [])
    next_page = cursor.get("page", 1)
    if not urls:
        page = next_page
        rows = qiita_items_page(encoded_tag, page, PAGE_SIZE)
        urls = [row["url"] for row in rows]
        cursor["posted"] = {article_url("Qiita", row["url"]): posting_time(row["posted"]) for row in rows}
        next_page = page + 1 if len(rows) == PAGE_SIZE and page < 100 else 1
    pending = {}
    for url in urls:
        link = article_url("Qiita", url)
        if link and identify(link) not in known:
            pending.setdefault(identify(link), link)
    cursor["page"] = next_page
    cursor["pending"] = list(pending.values())
    return cursor["pending"]


def collect_past(state, settings, result, current, deleted, progress, period):
    if (settings.get("backfill") is not True or settings.get("expanded") is not True
            or "Qiita" not in settings["sites"] or result["stopReason"]):
        return
    tags = [f["name"] for f in settings.get("feeds", []) if f["kind"] == "qiitaTags"]
    if not tags or not current():
        return
    try:
        subscriptions(settings, "Qiita")
    except ValueError:
        # The regular pass already reported the invalid subscription.
        return
    previous = state.get("qiitaHistory", {})
    last = previous.get("lastTag")
    tag = tags[(tags.index(last) + 1) % len(tags)] if last in tags else tags[0]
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

    notify("取得中")
    try:
        pending = candidates(encoded_tag, cursor, known)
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

    unknown = 0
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
            retry = ("アクセス制限で中断" if isinstance(exc, RateLimited) else
                     "次の巡回で再試行" if url not in retried else "再試行の上限に到達")
            entry = dict(url=url, posted=cursor.get("posted", {}).get(url, ""), sources=[label])
            failure = article_failure("Qiita", entry, exc, retry, period)
            if failure:
                result.setdefault("articleFailures", {})[identify(url)] = failure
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
        page["posted"] = prefer_posted(page.get("posted", ""), cursor.get("posted", {}).get(url, ""))
        day = posting_day(page["posted"], period.clock)
        if not day:
            result["undated"][identify(url)] = dict(s="Qiita", title=page["title"], url=url, posted=page["posted"])
            unknown += 1
        if not day or day >= period.first:
            pending.remove(url)
            continue
        if not page["fullText"]:
            errors.append("本文取得失敗（抜粋のみ）")
            failure = article_failure("Qiita", dict(page, sources=[label]), ValueError("本文不足"),
                                      "抜粋のみのため自動再試行なし", period)
            if failure:
                result.setdefault("articleFailures", {})[identify(url)] = failure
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
        if page["fullText"]:
            result.setdefault("recovered", []).append(page["key"])
        pending.remove(url)
        count += 1

    cursor["retry"] = [url for url in pending if url in retried]
    dates = cursor.get("posted", {})
    cursor["posted"] = {url: dates[url] for url in pending if url in dates}
    result["stamp"] = stamp()
    if errors and "calendar" in result:
        result["calendar"]["problems"][label] = "、".join(errors)
    details = f"{label} 追加{count}件・投稿時刻不明{unknown}件・候補残り{len(pending)}件"
    result["message"] = result["message"] + " / " + "　".join([details, *errors])
