"""Collect at most two new articles per source for a user-approved query."""
import hashlib
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

from discovery import QUERY_LIMIT, matches_site, search, summarize
from reader import preview

JST = timezone(timedelta(hours=9))


def stamp():
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M")


def identify(url):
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


ARTICLE_PATHS = {"Qiita": "/items/", "Zenn": "/articles/", "X": "/status/"}


def candidates(site, terms):
    for item in search(" OR ".join(terms), site):
        url = item["url"]
        path = urlsplit(url).path
        if not path.strip("/") or ARTICLE_PATHS.get(site, "") not in path:
            continue
        yield url


def collect(settings, state, current):
    # Older daily settings can exceed the search limit. Keep whole approved terms.
    terms = settings["terms"][:8]
    while terms and len(" OR ".join(terms)) > QUERY_LIMIT:
        terms.pop()
    if not terms:
        raise ValueError("取得語が必要です。")
    seen = set(state["removed"]) | {x["key"] for x in state["items"]}
    added, messages = [], []
    if len(terms) < len(settings["terms"]):
        messages.append(f"検索文字数の上限により先頭{len(terms)}語を使用しました。")
    for site in settings["sites"]:
        count = errors = 0
        if not current():
            return None
        try:
            for url in candidates(site, terms):
                if identify(url) in seen:
                    continue
                if not current():
                    return None
                try:
                    page = preview(url)
                except ValueError as exc:
                    errors += 1
                    if "429" in str(exc) or errors >= 3:
                        break
                    continue
                if site not in ARTICLE_PATHS and not matches_site(page["url"], site):
                    errors += 1
                    continue
                key = identify(page["url"])
                body = (page["title"] + " " + page["text"]).lower()
                if key in seen or any(t in body for t in settings["exclude"]):
                    continue
                page.update(s=site, date=stamp()[:10], time=stamp()[-5:], history=[], saved=[],
                            key=key, user="", star=False, tags=[], summary="")
                try:
                    page.update(summarize(page["text"]))
                except ValueError:
                    errors += 1
                    page["summaryFailed"] = True
                seen.add(key)
                added.append(page)
                count += 1
                if count == 2:
                    break
            messages.append(f"{site} 新規{count}件・取得/要約失敗{errors}件")
        except ValueError as exc:
            messages.append(f"{site}：{exc}")
    return {"items": added, "message": " / ".join(messages), "stamp": stamp()}
