"""Fetch selected public articles from verified failures or official feeds."""
from collections import Counter
from datetime import date as calendar_date
from urllib.parse import urlsplit

import cli_usage
from collect import (failure_reason, identify, known_keys, matching_rss, official_entries, publication,
                     retry_url, revision, search_queries, seen_before, update_kind)
from discovery import UsageLimitError, summarize
from periods import collection_period, posting_day
from reader import OFFICIAL_RSS, RateLimited, prefer_posted, preview, stamp


def missing_rss(state, day, check_version, *, selected_sites=None):
    daily = state["settings"].get("daily") or {}
    sites = [s for s in OFFICIAL_RSS if s in daily.get("sites", [])]
    if not sites or daily.get("officialRss") is not True or daily.get("publicTermsOnly") is not True:
        raise ValueError("日次取得の設定で公式RSSと取得元を選んでください。")
    queries = search_queries(daily["terms"], "", [])
    if not queries:
        raise ValueError("日次取得の公開検索語を設定してください。")
    try:
        canonical = calendar_date.fromisoformat(day).isoformat()
    except (TypeError, ValueError):
        raise ValueError("日次取得の対象日を確認してください。") from None
    period = collection_period(state["settings"], daily=day)
    if canonical != day or day < "0001-01-02" or day + " " + period.clock > stamp():
        raise ValueError("終了した日次取得の対象日を指定してください。")
    if selected_sites is not None:
        if not selected_sites.issubset(sites):
            raise ValueError("取得する記事を選び直してください。")
        sites = [s for s in sites if s in selected_sites]

    terms = [query[1] for query in queries if query]
    known = known_keys(state)
    candidates, errors = {}, {}
    for site in sites:
        check_version()
        try:
            entries = official_entries(site)
        except ValueError as exc:
            errors[site] = failure_reason(exc)
            continue
        for entry in matching_rss(site, entries, terms, period):
            url = entry["url"]
            if seen_before(url, known):
                continue
            key = identify(url)
            candidates.setdefault(key, dict(key=key, site=site, url=url, title=entry["title"], posted=entry["posted"]))
    check_version()
    rows = sorted(candidates.values(), key=lambda e: e["posted"], reverse=True)
    return dict(entries=rows, errors=errors, period=period.label)


def recover_rss(state, day, selection, check_version):
    if (not isinstance(selection, list) or not selection
            or not all(isinstance(e, dict) and isinstance(e.get("site"), str)
                       and isinstance(e.get("key"), str) for e in selection)
            or len({e["key"] for e in selection}) != len(selection)):
        raise ValueError("取得する記事を選び直してください。")
    counts = Counter(e["site"] for e in selection)
    if max(counts.values()) > 10:
        raise ValueError("1回につき各社10件まで選べます。")
    scan = missing_rss(state, day, check_version, selected_sites=set(counts))
    errors = scan["errors"]
    if errors:
        raise ValueError("公式RSSを再確認できませんでした。" +
                         "、".join(f"{site}（{reason}）" for site, reason in errors.items()))
    candidates = {e["key"]: e for e in scan["entries"]}
    if any(candidates.get(e["key"]) != e for e in selection):
        raise ValueError("候補が変わりました。未保存記事を探し直してください。")

    # Use only the server's freshly resolved URLs, never the submitted article data.
    pending = {e["key"]: dict(candidates[e["key"]], sources=["公式RSS"]) for e in selection}
    result = fetch_selected(state, pending, list(pending), check_version, rss=True)
    result["skipped"] = [dict(title=e["title"] or e["url"], reason=e.get("reason", "中断のため未実行"))
                         for key, e in pending.items() if key not in result["recovered"]]
    return result


def failure_day(entry):
    return posting_day(entry["posted"]) or entry["day"]


def retry_articles(state, keys, day, check_version):
    pending = state.get("articleFailures", {})
    removed = set(state["removed"])
    if (not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys)
            or len(set(keys)) != len(keys)):
        raise ValueError("再取得する記事を選んでください。")
    for key in keys:
        entry = pending.get(key)
        if (not entry or not entry["url"] or retry_url(entry["site"], entry["url"]) != entry["url"]
                or identify(entry["url"]) != key or seen_before(entry["url"], removed)
                or failure_day(entry) != day):
            raise ValueError("対象が変わりました。画面を再読み込みしてください。")

    return fetch_selected(state, pending, keys, check_version)


def fetch_selected(state, pending, keys, check_version, *, rss=False):
    prefs = state["settings"]["daily"] if rss else state["settings"]
    existing = {identify(x["url"]): x for x in state["items"] if x.get("url")}
    result = dict(items=[], changes=[], recovered=[], stopReason="")
    limited = set()
    for key in keys:
        entry = pending[key]
        site, url = entry["site"], entry["url"]
        if site in limited:
            if rss:
                entry["reason"] = "アクセス制限のため未実行"
            continue
        check_version()
        # Older Qiita failures could store the draft date in both posted and day.
        # The original period end cannot be recovered from such a record.
        if entry.get("dayFromRetry") or (site == "Qiita" and not entry.get("qiitaPublished")
                                         and posting_day(entry["posted"])):
            entry.update(posted="", day=stamp()[:10], dayFromRetry=True)
        try:
            page = preview(url, check_length=True, same_article=True)
            if retry_url(site, page["url"]) != url:
                raise ValueError("転送先")
            if not page["fullText"] or not page["text"].strip():
                raise ValueError("本文")
        except ValueError as exc:
            entry.update(stamp=stamp(), reason=failure_reason(exc), retry="手動再取得に失敗。自動再試行なし")
            if isinstance(exc, RateLimited):
                limited.add(site)
            continue

        old = existing.get(key)
        posted = entry["posted"] if rss else prefer_posted(entry["posted"], publication(page, site))
        posted = prefer_posted(old.get("posted") if old else "", posted)
        if not posting_day(posted):
            entry.update(stamp=stamp(), reason="投稿時刻不明", retry="登録・要約を見送り")
            continue
        if site == "Qiita":
            entry.update(posted=posted, day=posting_day(posted), qiitaPublished=True)
            entry.pop("dayFromRetry", None)
        text = (page["title"] + " " + page["text"]).lower()
        if any(term in text for term in prefs.get("exclude", [])):
            entry.update(stamp=stamp(), reason="現在の除外語に該当", retry="登録・要約を見送り")
            continue
        date, time = stamp().split()
        page.update(key=key, url=url, s=site, posted=posted, sources=entry["sources"], date=date,
                    time=time, user=urlsplit(url).path.split("/")[1] if site in ("Qiita", "Zenn") else "",
                    history=[], saved=[], star=False, excerpt=False, summaryFailed=False)
        kind = update_kind(old, page) if old else "summarize"
        if kind == "summarize":
            check_version()
            try:
                with cli_usage.source(site):
                    page.update(summarize(page["text"], before_send=check_version))
            except ValueError as exc:
                entry.update(stamp=stamp(), reason="本文取得後の要約に失敗", retry="保存を見送り")
                if isinstance(exc, UsageLimitError):
                    result["stopReason"] = str(exc)
                    break
                continue
        if old:
            change = dict(key=old["key"], sources=entry["sources"], posted=posted)
            if kind == "text":
                change.update(before=revision(old), text=page["text"])
            elif kind == "summarize":
                change.update(before=revision(old), page=page)
            result["changes"].append(change)
        else:
            result["items"].append(page)
        result["recovered"].append(key)
    return result
