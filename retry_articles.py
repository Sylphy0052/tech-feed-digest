"""Retry only the public articles selected from the server's unresolved failures."""
from urllib.parse import urlsplit

from collect import (failure_reason, identify, publication, retry_url, revision, seen_before,
                     update_kind)
from discovery import UsageLimitError, summarize
from periods import cutoff, posting_day
from reader import RateLimited, prefer_posted, preview, stamp


def failure_day(entry, clock):
    return posting_day(entry["posted"], clock) or entry["day"]


def retry_articles(state, keys, day, check_version):
    pending = state.get("articleFailures", {})
    removed = set(state["removed"])
    clock = cutoff(state["settings"])
    if (not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys)
            or len(set(keys)) != len(keys)):
        raise ValueError("再取得する記事を選んでください。")
    for key in keys:
        entry = pending.get(key)
        if (not entry or not entry["url"] or retry_url(entry["site"], entry["url"]) != entry["url"]
                or identify(entry["url"]) != key or seen_before(entry["url"], removed)
                or failure_day(entry, clock) != day):
            raise ValueError("対象が変わりました。画面を再読み込みしてください。")

    existing = {identify(x["url"]): x for x in state["items"] if x.get("url")}
    result = dict(items=[], changes=[], recovered=[], stopReason="")
    limited = set()
    for key in keys:
        entry = pending[key]
        site, url = entry["site"], entry["url"]
        if site in limited:
            continue
        check_version()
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
        posted = prefer_posted(entry["posted"], publication(page, site))
        posted = prefer_posted(old.get("posted") if old else "", posted)
        if not posting_day(posted, clock):
            entry.update(stamp=stamp(), reason="投稿時刻不明", retry="登録・要約を見送り")
            continue
        text = (page["title"] + " " + page["text"]).lower()
        if any(term in text for term in state["settings"].get("exclude", [])):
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
