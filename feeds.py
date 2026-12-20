"""Explicit subscriptions and official RSS feeds. Never accept arbitrary feed URLs."""
import re
import unicodedata
from collections import Counter
from email.utils import parsedate_to_datetime
from time import sleep
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree

from discovery import SITES, article_path
from periods import posting_day
from reader import (BLOG_FEEDS, NOTE_TAG_FEED, OFFICIAL_RSS, RELEASE_FEED, REPOSITORY,
                    Article, RateLimited, TemporaryConnectionError,
                    note_url, posting_time, prefer_posted, preview, stamp)

DIRECT_ONLY = {"GitHub", *BLOG_FEEDS}
SOURCES = {
    "GitHub": (("githubReleases", "リリース", ""),),
    "Rust Blog": (("rustBlog", "公式Atom", ""),),
    "Go Blog": (("goBlog", "公式Atom", ""),),
    "Qiita": (("qiitaTags", "タグ", "tags/"), ("qiitaUsers", "ユーザー", "")),
    "Zenn": (("zennTopics", "トピック", "topics/"), ("zennUsers", "ユーザー", "")),
}
HOSTS = {"Qiita": "qiita.com", "Zenn": "zenn.dev"}


def subscriptions(settings, site):
    feeds = settings.get("feeds", [])
    targets = {}
    for key, label, prefix in SOURCES.get(site, ()):
        for feed in feeds:
            if feed["kind"] != key:
                continue
            value, limit = feed["name"], feed["limit"]
            if type(limit) is not int or not 1 <= limit <= 100:
                raise ValueError("対象件数は1〜100件の整数で指定してください。")
            if site == "GitHub":
                if not isinstance(value, str) or not re.fullmatch(REPOSITORY, value):
                    raise ValueError("公開リポジトリを所有者名/リポジトリ名で指定してください。")
                url = f"https://api.github.com/repos/{value.lower()}/releases?per_page={limit}"
            elif site in BLOG_FEEDS:
                url = BLOG_FEEDS[site]
                value = urlsplit(url).hostname
            elif not re.fullmatch(r"[\w+#.-]{1,80}", value) or value in (".", ".."):
                raise ValueError(f"{site}の{label}を確認してください。")
            else:
                url = f"https://{HOSTS[site]}/{prefix}{quote(value, safe='')}/feed"
            targets[url] = (f"{site} {label}「{value}」", limit)
    if site in DIRECT_ONLY and not targets:
        raise ValueError("購読先が設定されていません。")
    return targets


def article_url(site, url):
    target = urlsplit(url)
    section = "items" if site == "Qiita" else "articles"
    if (target.scheme != "https" or target.netloc != HOSTS[site]
            or not re.fullmatch(rf"/[\w-]+/{section}/[\w-]+/?", target.path)):
        return ""
    return f"https://{target.netloc}{target.path.rstrip('/')}"


def feed_elements(xml):
    # Reject DTDs before the XML parser can expand entities.
    if re.search(r"<!DOCTYPE|<!ENTITY", xml, re.I):
        raise ValueError("外部定義のあるフィードは扱えません。")
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError as exc:
        raise ValueError("フィードのXMLを読めませんでした。") from exc
    if root.tag.split("}")[-1] == "feed":
        entries = root.findall("{*}entry")
    elif root.tag == "rss" and root.find("channel") is not None:
        entries = root.findall("channel/item")
    else:
        raise ValueError("RSSまたはAtomの形式を確認してください。")
    return entries


def parse_feed(site, xml, stats=None):
    entries = feed_elements(xml)
    if stats is not None:
        stats["RSS候補"] += len(entries)
    for entry in entries:
        link = next((e for e in entry.findall("{*}link") if e.get("rel", "alternate") == "alternate"), None)
        raw = (link.get("href") or link.text or "").strip() if link is not None else ""
        try:
            if site == "note":
                url = note_url(raw)
            elif site in OFFICIAL_RSS:
                target = urlsplit(raw)
                path = article_path(raw, site)
                url = ("https://" + target.netloc + path if path and target.scheme == "https"
                       and target.netloc == SITES[site] else "")
            else:
                url = article_url(site, raw)
        except ValueError:
            url = ""
        if not url:
            if stats is not None:
                stats["対象外URL"] += 1
            continue
        posted = entry.findtext("{*}published") or entry.findtext("{*}pubDate") or ""
        if posted and not re.match(r"^\d{4}-\d{2}-\d{2}", posted):
            try:
                posted = parsedate_to_datetime(posted).isoformat()
            except (ValueError, TypeError, OverflowError):
                posted = ""
        excerpt = (entry.findtext("{*}description") or entry.findtext("{*}summary")
                   or entry.findtext("{*}content") or "").strip()
        yield dict(url=url, title=(entry.findtext("{*}title") or "").strip()[:200],
                   posted=posting_time(posted), text=excerpt[:32000], fullText=False,
                   user=urlsplit(url).path.split("/")[1])


# Tags select feeds. Only the article's own words influence its priority.
NOTE_TECH = re.compile(
    r"(?<![a-z])(?:lora|sora|veo|flux|kling|tts|mcp|llm|gpu)(?![a-z])|"
    r"claude|codex|gemini|ハーネス|python|ai ?コーディング|ai ?駆動開発|エージェント|copilot|cursor|github|"
    r"音声生成|音声合成|音声モデル|読み上げ|ボイス|画像生成|動画生成|画像 ?ai|動画 ?ai|生成 ?ai|comfy ?ui|"
    r"nano ?banana|seedance|grok|midjourney|stable ?diffusion|pixverse|attention|"
    r"ワークフロー|プロンプト")
NOTE_PRACTICE = re.compile(
    r"手順|使い方|使ってみ|やり方|作り方|方法|設定|構築|実装|自動化|導入|入れてみ|連携|環境|対処|解決|"
    r"エラー|原因|不具合|復旧|復活|消えた|できない|比較|検証|実測|測定|速度|高速|速い|性能|精度|"
    r"ベンチマーク|試した|試して|解説|改善|最適化|チュートリアル")


def note_priority(entry):
    def normalize(text):
        return " ".join(unicodedata.normalize("NFKC", text).casefold().split())

    title = normalize(entry["title"])
    technical = NOTE_TECH.search(title)
    practical = NOTE_PRACTICE.search(title)
    if technical and practical:
        return 3
    description = Article()
    description.feed(entry["text"])
    description.close()
    excerpt = normalize(" ".join(description.body))
    if technical and NOTE_PRACTICE.search(excerpt):
        return 2
    if NOTE_TECH.search(excerpt) and (practical or NOTE_PRACTICE.search(excerpt)):
        return 1
    return 0


def note_tag_feeds(rows):
    if not isinstance(rows, list) or len(rows) > 3:
        raise ValueError("noteのタグは3行までです。")
    feeds = {}
    for index, row in enumerate(rows):
        if not isinstance(row, list) or not 1 <= len(row) <= 8:
            raise ValueError("noteのタグは1行1〜8個で指定してください。")
        for tag in row:
            url = f"https://note.com/hashtag/{tag}/rss"
            if not isinstance(tag, str) or not NOTE_TAG_FEED.fullmatch(url):
                raise ValueError("noteのタグ名を確認してください。")
            feeds.setdefault(url, (index, tag))
    return feeds


def qiita_items_page(encoded_tag, page, limit):
    if type(page) is not int or not 1 <= page <= 100:
        raise ValueError("Qiitaのページ番号は1〜100で指定してください。")
    api = f"https://qiita.com/api/v2/tags/{encoded_tag}/items?page={page}&per_page={limit}"
    return preview(api, qiita=True)["items"]


def published_entries(site, url, data):
    # These endpoints supply the article itself. Never follow links in the feed.
    if site == "GitHub":
        repo = RELEASE_FEED.fullmatch(url)[1]
        releases = data["releases"]
        if not isinstance(releases, list):
            raise ValueError("GitHubのリリース一覧の形式を確認してください。")
        fields = ("html_url", "name", "body", "published_at", "tag_name")
        for row in releases:
            if (not isinstance(row, dict) or type(row.get("draft")) is not bool
                    or any(row.get(k) is not None and not isinstance(row[k], str) for k in fields)):
                raise ValueError("GitHubのリリース情報を読めませんでした。")
            if row["draft"]:
                continue
            link = row.get("html_url") or ""
            if not re.fullmatch(rf"https://github\.com/{re.escape(repo)}/releases/tag/[^?#\\\s]+", link, re.I | re.ASCII):
                raise ValueError("購読中のリポジトリのリリースURLを確認できませんでした。")
            text = (row.get("body") or "").strip()
            title = row.get("name") or row.get("tag_name") or ""
            yield dict(url=link, title=title[:200], user=repo, posted=posting_time(row.get("published_at") or ""),
                       text=text[:32000], fullText=bool(text))
        return

    pattern = (r"https://blog\.rust-lang\.org/\d{4}/\d{2}/\d{2}/[\w.-]+/" if site == "Rust Blog"
               else r"https://go\.dev/blog/[\w.-]+")
    for entry in feed_elements(data["xml"]):
        link = next((e.get("href") for e in entry.findall("{*}link") if e.get("rel", "alternate") == "alternate"), "")
        if not re.fullmatch(pattern, link or "", re.ASCII):
            raise ValueError("公式ブログの記事URLを確認できませんでした。")
        article = Article()
        content = entry.findtext("{*}content") or ""
        article.feed(content or entry.findtext("{*}summary") or "")
        article.close()
        text = "\n".join(article.body)
        yield dict(url=link, title=(entry.findtext("{*}title") or "").strip()[:200],
                   posted=posting_time(entry.findtext("{*}published") or ""), text=text[:32000],
                   fullText=bool(text and content))


def feed_entries(site, url, limit, expanded, current, period, observed, lookback_hours=0):
    data = preview(url, feed=True)
    seen = set()
    outside_period = set()

    def eligible(entry):
        day = posting_day(entry["posted"], period.clock)
        if day:
            observed.add(day)
            if not period.contains(day):
                return False
        if entry["url"] in seen:
            return False
        seen.add(entry["url"])
        return True

    # Defer late arrivals so they cannot displace current entries in an unsorted feed.
    late = {}
    entries = published_entries(site, url, data) if site in DIRECT_ONLY else parse_feed(site, data["xml"])
    for entry in entries:
        if period.in_lookback(entry["posted"], lookback_hours):
            late.setdefault(entry["url"], entry)
            continue
        if eligible(entry):
            yield entry
        elif entry["url"] not in seen:
            outside_period.add(entry["url"])
        if len(seen) >= limit:
            return
    for link, entry in late.items():
        if link not in seen:
            seen.add(link)
            yield entry
            if len(seen) >= limit:
                return
    prefix = "https://qiita.com/tags/"
    if not expanded or not url.startswith(prefix):
        return
    tag = url[len(prefix):-len("/feed")]
    # A historical request can skip several pages of newer posts.
    size = 100 if period.historical else limit
    for number in range(1, 11 if period.historical else 2):
        if not current():
            return
        rows = qiita_items_page(tag, number, size)
        older = False
        for item in rows:
            link = article_url(site, item["url"])
            if not link:
                continue
            # The API gives search bounds, not a posting time. A draft created
            # before the window may have been published during it.
            created = posting_day(item.get("created"), period.clock)
            updated = posting_day(item.get("updated"), period.clock)
            if updated and updated < period.first:
                older = True
                continue
            if link in outside_period or (created and created > period.last):
                continue
            entry = dict(url=link, title=item["title"], text=item["text"], fullText=False, posted="",
                         user=urlsplit(link).path.split("/")[1])
            if eligible(entry):
                yield entry
            if len(seen) >= limit:
                return
        if len(rows) < size or older:
            return


def feed_pages(site, targets, identify, removed, failures, current, *, period, observed, expanded=False,
               limited_sites=None, failed_feeds=None, deleted=None, retry_counts=None, on_failure=None, skip_body=None,
               lookback_hours=0):
    def is_removed(page):
        return page["key"] in removed or (deleted and deleted(page["url"]))

    def merge_posted(previous, candidate):
        # Keep a current timestamp when another topic lists the same URL as a late arrival.
        if lookback_hours and previous != candidate:
            was_current = period.contains(posting_day(previous, period.clock))
            is_current = period.contains(posting_day(candidate, period.clock))
            if was_current != is_current:
                return candidate if is_current else previous
        return prefer_posted(previous, candidate)

    articles = {}
    if limited_sites is None:
        limited_sites = set()
    if retry_counts is None:
        retry_counts = Counter()
    for url, (label, limit) in targets.items():
        if not current():
            return
        try:
            entries = feed_entries(site, url, limit, expanded, current, period, observed, lookback_hours)
            date, clock = stamp().split()
            for entry in entries:
                key = identify(entry["url"])
                if key in removed:
                    continue
                page = articles.setdefault(key, dict(entry, key=key, sources=[], date=date, time=clock))
                page["text"] = page["text"] or entry["text"]
                page["title"] = page["title"] or entry["title"]
                page["posted"] = merge_posted(page["posted"], entry["posted"])
                if label not in page["sources"]:
                    page["sources"].append(label)
        except ValueError as exc:
            if failed_feeds is not None:
                failed_feeds.add(url)
            failures[label, str(exc)] += 1
            if isinstance(exc, RateLimited):
                limited_sites.add(site)
                break
    pages = articles.values()
    if lookback_hours:
        pages = sorted(pages, key=lambda page: period.in_lookback(page["posted"], lookback_hours))
    for page in pages:
        if not current():
            return
        if is_removed(page) or (skip_body and skip_body(page)):
            continue
        stage = "、".join(page["sources"]) + " 本文取得"
        if site in DIRECT_ONLY:
            if not page["text"]:
                failures[stage, "配信に本文がありません。"] += 1
        elif site in limited_sites:
            failures[stage, "HTTP 429のため本文取得を見送りました。"] += 1
            if on_failure:
                on_failure(page, RateLimited(HOSTS[site]), "アクセス制限で接続を見送り")
        else:
            retried = False
            try:
                try:
                    body = preview(page["url"], check_length=True)
                except TemporaryConnectionError:
                    sleep(1)
                    if not current():
                        return
                    if is_removed(page):
                        continue
                    retried = True
                    retry_counts["attempted"] += 1
                    body = preview(page["url"], check_length=True)
                if not article_url(site, body["url"]) or identify(body["url"]) != page["key"]:
                    raise ValueError("記事の転送先を確認できませんでした。")
                if not body["text"].strip():
                    raise ValueError("公開本文が不足しています。")
                page.update(text=body["text"], fullText=body["fullText"],
                            title=page["title"] or body["title"],
                            posted=prefer_posted(body.get("posted", ""), page["posted"]))
                if not page["fullText"]:
                    # Keep the description as an excerpt, but the body is still missing.
                    raise ValueError("公開本文が不足しています。")
                if retried:
                    retry_counts["recovered"] += 1
            except ValueError as exc:
                failures[stage, str(exc)] += 1
                if on_failure:
                    on_failure(page, exc, "1回再試行しても失敗" if retried else "一時的な通信障害の判定に該当せず")
                if isinstance(exc, RateLimited):
                    limited_sites.add(site)
        page["title"] = page["title"] or page["url"]
        yield page
