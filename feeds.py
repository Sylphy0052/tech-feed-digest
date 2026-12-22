"""Explicit subscriptions and official RSS feeds. Never accept arbitrary feed URLs."""
import re
import unicodedata
from collections import Counter
from datetime import date, timedelta
from email.utils import parsedate_to_datetime
from time import sleep
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree

from changelogs import KINDS as CHANGELOG_KINDS
from discovery import SITES, article_path
from periods import posting_day
from reader import (ARXIV_FEEDS, BLOG_FEEDS, NOTE_TAG_FEED, OFFICIAL_RSS, POPULAR_FEED, RELEASE_FEED, REPOSITORY,
                    Article, RateLimited, TemporaryConnectionError,
                    note_url, posting_time, prefer_posted, preview, stamp)

CHANGELOG_SITES = {"Claude Docs", "OpenAI Docs"}
DIRECT_ONLY = {"GitHub", "arXiv", "Hugging Face", *BLOG_FEEDS, *CHANGELOG_SITES}
# These show what is new today, so hourly checks and earlier periods leave them out.
DAILY_ONLY = {"githubPopular": "人気リポジトリ", "arxivPapers": "論文"}
# Votes need a day to build up, so hourly checks leave these out too. Past lists stay available, so earlier periods do not.
# Changelogs are large pages that change a few times a day at most.
NOT_HOURLY = {*DAILY_ONLY, "dailyPapers", *CHANGELOG_KINDS}
SOURCES = {
    # Releases come first: they share an hourly request allowance with READMEs.
    "GitHub": (("githubReleases", "リリース", ""), ("githubPopular", "人気リポジトリ", "")),
    "Rust Blog": (("rustBlog", "公式Atom", ""),),
    "Go Blog": (("goBlog", "公式Atom", ""),),
    "arXiv": (("arxivPapers", "論文", ""),),
    "Hugging Face": (("dailyPapers", "注目の論文", ""),),
    "Claude Docs": (("claudeDocs", "更新履歴", ""),),
    "OpenAI Docs": (("openaiDocs", "更新履歴", ""),),
    "Qiita": (("qiitaTags", "タグ", "tags/"), ("qiitaUsers", "ユーザー", "")),
    "Zenn": (("zennTopics", "トピック", "topics/"), ("zennUsers", "ユーザー", "")),
}
HOSTS = {"Qiita": "qiita.com", "Zenn": "zenn.dev"}
POPULAR_DAYS = 30
POPULAR_STARS = 50
POPULAR_SEARCHES = 5
POPULAR_LIMIT = 20
README_LIMIT = 20
PAPER_SEARCHES = 5
PAPER_LIMIT = 20
# arXiv asks for at most one request every three seconds and cuts a feed at 2,000 papers.
ARXIV_INTERVAL = 3
ARXIV_FEED_SIZE = 2000
DAILY_PAPERS_HOST = "huggingface.co"
DAILY_PAPERS_VOTES = 10
DAILY_PAPERS_DAYS = 31
DAILY_PAPERS_PAGE = 100
DAILY_PAPERS_PAGES = 3
DAILY_PAPERS_AUTHORS = 20
DAILY_PAPERS_TIMEOUTS = 2  # Also stated in the skip message and README.
PAPER_URL = re.compile(r"https?://(?:(?:www|export)\.)?arxiv\.org/(?:abs|html|pdf)/"
                       r"(\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?(?:\.pdf)?/?(?:[?#].*)?", re.ASCII)
SEARCH_WORDS = re.compile(r"[\w+#.-]+(?: [\w+#.-]+)*")


def popular_url(words):
    # Qualifiers and operators could widen the search beyond what the settings page describes.
    if (not isinstance(words, str) or not SEARCH_WORDS.fullmatch(words) or len(words) > 80
            or {"AND", "OR", "NOT"}.intersection(words.split())):
        raise ValueError("人気リポジトリの検索語を確認してください。")
    since = date.fromisoformat(stamp()[:10]) - timedelta(days=POPULAR_DAYS)
    query = f"{words} created:>={since} stars:>={POPULAR_STARS} fork:false archived:false"
    return ("https://api.github.com/search/repositories?q=" + quote(query, safe="")
            + "&sort=stars&order=desc&per_page=100")


def fold(text):
    """Ignore case, and treat hyphens and line breaks as spaces."""
    return re.sub(r"[\s\u2010\u2011-]+", " ", text).strip().casefold()


def paper_pattern(words):
    if (not isinstance(words, str) or not SEARCH_WORDS.fullmatch(words) or len(words) > 80
            or not re.search(r"\w", words)):
        raise ValueError("論文の検索語を確認してください。")
    # Match whole words, so that RAG does not find storage. Only the last word may be plural.
    return re.compile(rf"(?<![\w+#]){re.escape(fold(words))}s?(?![\w+#])")


def subscriptions(settings, site, *, recent=True):
    """Map each source to its label and limit. Papers share three feeds, so their key is not a URL to open."""
    feeds = settings.get("feeds", [])
    if site == "arXiv" and sum(feed["kind"] == "arxivPapers" for feed in feeds) > PAPER_SEARCHES:
        raise ValueError(f"論文の購読は{PAPER_SEARCHES}件までにしてください。")
    if site == "GitHub" and sum(feed["kind"] == "githubPopular" for feed in feeds) > POPULAR_SEARCHES:
        raise ValueError(f"人気リポジトリの購読は{POPULAR_SEARCHES}件までにしてください。")
    skipped = False
    targets = {}
    for key, label, prefix in SOURCES.get(site, ()):
        for feed in feeds:
            if feed["kind"] != key:
                continue
            value, limit = feed["name"], feed["limit"]
            if type(limit) is not int or not 1 <= limit <= 100:
                raise ValueError("対象件数は1〜100件の整数で指定してください。")
            if key in CHANGELOG_KINDS:
                targets.update({page: (source.label, limit) for page, source in CHANGELOG_KINDS[key].items()})
                continue
            if key == "githubPopular":
                if limit > POPULAR_LIMIT:
                    raise ValueError(f"人気リポジトリの件数は1〜{POPULAR_LIMIT}件で指定してください。")
                url = popular_url(value)
            elif key == "arxivPapers":
                if limit > PAPER_LIMIT:
                    raise ValueError(f"論文の件数は1〜{PAPER_LIMIT}件で指定してください。")
                paper_pattern(value)
                url = "arxiv:" + value
            elif key == "dailyPapers":
                if limit > PAPER_LIMIT:
                    raise ValueError(f"注目の論文の件数は1〜{PAPER_LIMIT}件で指定してください。")
                url = value = DAILY_PAPERS_HOST
            elif site == "GitHub":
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
            if key in DAILY_ONLY and not recent:
                skipped = True
                continue
            targets[url] = (f"{site} {label}「{value}」", limit)
    if site in DIRECT_ONLY and not targets and not skipped:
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


def popular_rows(data):
    """Return public repositories with only the fields we use, and the number of unreadable entries."""
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("GitHubの検索結果の形式を確認してください。")
    rows, unreadable = [], 0
    for item in items:
        if not isinstance(item, dict):
            unreadable += 1
            continue
        name, about = item.get("full_name"), item.get("description")
        created = posting_time(item["created_at"]) if isinstance(item.get("created_at"), str) else ""
        if (type(item.get("id")) is not int or type(item.get("stargazers_count")) is not int
                or item.get("private") is not False or not created
                or not isinstance(name, str) or not re.fullmatch(REPOSITORY, name)
                or item.get("html_url") != f"https://github.com/{name}"
                or about is not None and not isinstance(about, str)):
            unreadable += 1
            continue
        rows.append(dict(id=item["id"], name=name, url=item["html_url"], about=" ".join((about or "").split()),
                         stars=item["stargazers_count"], created=created[:10]))
    return rows, unreadable


def search_popular(targets, failures, current, *, failed_feeds, record_stars=None):
    """Run every search and record the star counts before any article is read, so a later stop keeps them."""
    found = []
    limited = False
    for url, (label, limit) in targets.items():
        if limited:
            failed_feeds.add(url)
            failures[label, "アクセス制限のため見送りました。"] += 1
            continue
        if not current():
            return []
        try:
            rows, unreadable = popular_rows(preview(url, feed=True)["popular"])
        except ValueError as exc:
            failed_feeds.add(url)
            failures[label, str(exc)] += 1
            limited = isinstance(exc, RateLimited)
            continue
        if unreadable:
            failures[label, "形式が異なる検索結果を飛ばしました。"] += unreadable
        if record_stars:
            try:
                record_stars(rows)
            except ValueError as exc:
                failures[label, str(exc)] += 1
        found.append((label, limit, rows))
    return found


def popular_pages(found, identify, is_known, known_ids, exclude, failures, current, *, limited_sites):
    """Yield new repositories, most starred first. Rejected ones never use up a subscription's limit."""
    def excluded(text):
        return any(term in text.lower() for term in exclude)

    queues, labels = [], {}
    for label, limit, rows in found:
        for row in rows:
            labels.setdefault(row["id"], []).append(label)
        queues.append([label, limit, iter(rows)])

    taken = set()

    def next_row(rows):
        for row in rows:
            if (row["id"] not in taken and row["id"] not in known_ids and not is_known(row["url"])
                    and not excluded(row["name"] + " " + row["about"])):
                taken.add(row["id"])
                return row
        return None

    reads = 0
    # Take turns so that one broad search cannot use every README request.
    while queues:
        for queue in list(queues):
            label, limit, rows = queue
            row = next_row(rows) if limit else None
            if row is None:
                queues.remove(queue)
                continue
            if not current():
                return
            stage = label + " README取得"
            if "GitHub" in limited_sites:
                failures[stage, "アクセス制限のため見送りました。"] += 1
                return
            if reads == README_LIMIT:
                failures[stage, f"1回の取得の上限（{README_LIMIT}回）に達したため、残りを見送りました。"] += 1
                return
            reads += 1
            try:
                readme = preview(f"https://api.github.com/repos/{row['name']}/readme", feed=True)["readme"].strip()
            except ValueError as exc:
                failures[stage, str(exc)] += 1
                if isinstance(exc, RateLimited):
                    limited_sites.add("GitHub")
                    return
                continue
            if not readme and not row["about"]:
                failures[stage, "説明もREADMEもありません。"] += 1
                continue
            if excluded(readme):
                continue
            queue[1] -= 1
            found = stamp()
            day, clock = found.split()
            heading = f"GitHubリポジトリ {row['name']}\n作成日 {row['created']}、星 {row['stars']:,}（{found}時点）"
            text = "\n\n".join(filter(None, (heading, row["about"], readme)))
            # Dated when found: a repository gains stars days after it was created.
            yield dict(url=row["url"], key=identify(row["url"]), repoId=row["id"], user=row["name"],
                       title=": ".join(filter(None, (row["name"], row["about"])))[:200],
                       text=text[:32000], fullText=bool(readme), posted=posting_time(found + "+09:00"),
                       sources=labels[row["id"]], date=day, time=clock, discovered=True)


def split_popular(targets):
    popular = {url: target for url, target in targets.items() if POPULAR_FEED.fullmatch(url)}
    return {url: target for url, target in targets.items() if url not in popular}, popular


def paper_url(url):
    """Return the one address used for every version and format of an arXiv paper, or an empty string."""
    match = PAPER_URL.fullmatch(url)
    # The subject class in an old number is optional: math.GT/0309136 is math/0309136.
    return "https://arxiv.org/abs/" + re.sub(r"\.[A-Z]{2}/", "/", match[1]) if match else ""


def paper_spellings(paper):
    """Yield the addresses a deletion may have been recorded under before all of them shared one key."""
    number = paper.removeprefix("https://arxiv.org/abs/")
    for version in ("", *(f"v{n}" for n in range(1, 21))):
        for host in ("https://arxiv.org", "https://www.arxiv.org", "http://arxiv.org", "http://www.arxiv.org"):
            for page, suffix in (("abs", ""), ("html", ""), ("pdf", ""), ("pdf", ".pdf")):
                yield f"{host}/{page}/{number}{version}{suffix}"


def paper_rows(xml):
    """Return new and cross-listed papers, the number of entries, and the number of unreadable ones."""
    entries = feed_elements(xml)
    rows, unreadable = [], 0
    for entry in entries:
        kind = entry.findtext("{*}announce_type")
        if kind in ("replace", "replace-cross"):
            continue
        link = paper_url((entry.findtext("link") or "").strip())
        title = " ".join((entry.findtext("title") or "").split())
        abstract = re.sub(r"\AarXiv:\S+\s+Announce Type:\s*\S+\s*(?:Abstract:\s*)?", "",
                          (entry.findtext("description") or "").strip())
        try:
            announced = parsedate_to_datetime(entry.findtext("pubDate") or "").date().isoformat()
        except (ValueError, TypeError, OverflowError):
            announced = ""
        if kind not in ("new", "cross") or not link or not title or not abstract or not announced:
            unreadable += 1
            continue
        rows.append(dict(url=link, title=title, abstract=abstract, announced=announced,
                         authors=" ".join((entry.findtext("{*}creator") or "").split()),
                         fields=[field.text for field in entry.findall("category") if field.text]))
    return rows, len(entries), unreadable


def read_papers(failures, current, *, failed_feeds, retry_counts, notes):
    """Return papers from the three fixed feeds, each kept once, and the number of entries before filtering."""
    papers = {}
    empty = []
    total = 0
    limited = False
    requested = False

    def read(url):
        nonlocal requested
        if requested:
            sleep(ARXIV_INTERVAL)
            if not current():
                return None
        requested = True
        return preview(url, feed=True)

    for url in ARXIV_FEEDS:
        label = f"arXiv 配信（{url.rsplit('/', 1)[1]}）"
        if limited:
            failed_feeds.add(url)
            failures[label, "アクセス制限のため見送りました。"] += 1
            continue
        if not current():
            return [], 0
        try:
            try:
                data = read(url)
            except TemporaryConnectionError:
                retry_counts["attempted"] += 1
                data = read(url)
                if data:
                    retry_counts["recovered"] += 1
            if data is None:
                return [], 0
            rows, size, unreadable = paper_rows(data["xml"])
        except ValueError as exc:
            failed_feeds.add(url)
            failures[label, str(exc)] += 1
            limited = isinstance(exc, RateLimited)
            continue
        total += size
        if not size:
            empty.append(label)
        if unreadable:
            failures[label, "形式が異なる論文を飛ばしました。"] += unreadable
        if size >= ARXIV_FEED_SIZE:
            notes.append(f"{label}は上限の{ARXIV_FEED_SIZE:,}件に達したため、載っていない論文があり得ます")
        for row in rows:
            papers.setdefault(row["url"], row)
    if len(empty) == len(ARXIV_FEEDS):
        notes.append("配信なし（米国の土日は論文が配信されません。平日も続くときは、配信の形式が変わった可能性があります）")
    else:
        notes.extend(f"{label}は0件でした" for label in empty)
    return list(papers.values()), total


def paper_pages(targets, papers, identify, is_known, exclude, current, *, unmatched):
    """Yield new papers, title matches first. Rejected ones never use up a subscription's limit."""
    folded = [(row, fold(row["title"]), fold(row["abstract"])) for row in papers]
    queues, labels = [], {}
    for key, (label, limit) in targets.items():
        pattern = paper_pattern(key.removeprefix("arxiv:"))
        in_title = [row for row, title, _ in folded if pattern.search(title)]
        in_abstract = [row for row, title, abstract in folded
                       if not pattern.search(title) and pattern.search(abstract)]
        matches = in_title + in_abstract
        if not matches:
            unmatched.add(label)
        for row in matches:
            labels.setdefault(row["url"], []).append(label)
        queues.append([limit, iter(matches)])

    taken = set()

    def next_row(rows):
        for row in rows:
            text = (row["title"] + " " + row["abstract"]).lower()
            if row["url"] not in taken and not any(term in text for term in exclude) and not is_known(row["url"]):
                taken.add(row["url"])
                return row
        return None

    # Take turns so that a paper matching several rows does not always count against the first one.
    while queues:
        for queue in list(queues):
            row = next_row(queue[1]) if queue[0] else None
            if row is None:
                queues.remove(queue)
                continue
            if not current():
                return
            queue[0] -= 1
            found = stamp()
            day, clock = found.split()
            first_author, *others = row["authors"].split(", ")
            heading = f"arXivの論文（{row['announced']}配信）\n著者 {row['authors'] or '不明'}\n分野 {'、'.join(row['fields'])}"
            # Dated when found: the feed gives every paper the same announcement time.
            yield dict(url=row["url"], key=identify(row["url"]), user=(first_author + (" ほか" if others else ""))[:70],
                       title=row["title"][:200], text=f"{heading}\n\n{row['abstract']}"[:32000], fullText=False,
                       posted=posting_time(found + "+09:00"), sources=labels[row["url"]], date=day, time=clock,
                       discovered=True)


def daily_paper_days(period):
    """Return the lists to read, oldest first, and whether older ones were left out."""
    # A list opens at 09:00 in Japan. A scheduled morning run reads the previous day's, which has had time to gather votes.
    shift = timedelta(days=1 if period.clock else 0)
    first, last = (date.fromisoformat(day) - shift for day in (period.first, period.last))
    count = (last - first).days + 1
    days = [(last - timedelta(days=n)).isoformat() for n in reversed(range(min(count, DAILY_PAPERS_DAYS)))]
    return days, count > DAILY_PAPERS_DAYS


def clean_line(text):
    """Join lines, and replace lone surrogates, which JSON allows but the database cannot store."""
    return " ".join(text.encode("utf-8", "replace").decode().split())


def daily_paper_rows(data):
    """Return the readable papers in one page and the number of unreadable ones."""
    rows, unreadable = [], 0
    for entry in data:
        paper = entry.get("paper") if isinstance(entry, dict) else None
        paper = paper if isinstance(paper, dict) else {}
        number, title, abstract, votes = (paper.get(key) for key in ("id", "title", "summary", "upvotes"))
        link = paper_url("https://arxiv.org/abs/" + number) if isinstance(number, str) else ""
        if (not link or not isinstance(title, str) or not title.strip() or not isinstance(abstract, str)
                or not abstract.strip() or type(votes) is not int):
            unreadable += 1
            continue
        authors = paper.get("authors")
        names = [clean_line(author["name"])[:80] for author in (authors if isinstance(authors, list) else ())
                 if isinstance(author, dict) and isinstance(author.get("name"), str)]
        code = paper.get("githubRepo")
        if not isinstance(code, str) or not re.fullmatch(rf"https://github\.com/{REPOSITORY}/?", code, re.ASCII):
            code = ""
        rows.append(dict(url=link, number=link.removeprefix("https://arxiv.org/abs/"), title=clean_line(title),
                         abstract=abstract.encode("utf-8", "replace").decode().strip(), votes=votes, authors=names,
                         code=code))
    return rows, unreadable


def read_daily_papers(day, current, retry_counts):
    """Return the readable papers of one day, the number of unreadable ones, and whether the list was cut.

    Return None once the run has been stopped.
    """
    papers, unreadable = {}, 0
    for page in range(DAILY_PAPERS_PAGES):
        url = f"https://{DAILY_PAPERS_HOST}/api/daily_papers?date={day}&limit={DAILY_PAPERS_PAGE}&p={page}"
        if not current():
            return None
        try:
            data = preview(url, feed=True)["papers"]
        except TemporaryConnectionError:
            if not current():
                return None
            retry_counts["attempted"] += 1
            data = preview(url, feed=True)["papers"]
            retry_counts["recovered"] += 1
        if not isinstance(data, list):
            raise ValueError("Hugging Faceの論文一覧の形式が異なります。")
        rows, bad = daily_paper_rows(data)
        unreadable += bad
        for row in rows:
            papers.setdefault(row["url"], row)
        if len(data) < DAILY_PAPERS_PAGE:
            return list(papers.values()), unreadable, False
    return list(papers.values()), unreadable, True


def daily_paper_pages(targets, period, identify, is_known, exclude, failures, current, *, observed, failed_feeds,
                      retry_counts, notes, unmatched):
    """Yield the most upvoted papers of each day. Rejected ones are not replaced, or every rerun would dig deeper."""
    (key, (label, limit)), = targets.items()
    days, cut = daily_paper_days(period)
    if cut:
        notes.append(f"1回に読むのは{DAILY_PAPERS_DAYS}日分までのため、{days[0]}より前の一覧は読んでいません")
    empty, low, partly_low = [], [], []
    read = found = timeouts = 0
    skip_reason = ""
    for day in days:
        if not current():
            return
        source = f"{label} {day}の一覧"
        if skip_reason:
            failures[source, skip_reason] += 1
            continue
        try:
            result = read_daily_papers(day, current, retry_counts)
        except ValueError as exc:
            failed_feeds.add(key)
            failures[source, str(exc)] += 1
            timeouts += isinstance(exc, TemporaryConnectionError)
            if isinstance(exc, RateLimited):
                skip_reason = "アクセス制限のため見送りました。"
            elif timeouts >= DAILY_PAPERS_TIMEOUTS:
                skip_reason = "接続に失敗した日が2日になったため見送りました。"
            continue
        if result is None:
            return
        papers, unreadable, more = result
        read += 1
        cut = cut or more
        if unreadable:
            failures[source, "形式が異なる論文を飛ばしました。"] += unreadable
        if more:
            notes.append(f"{day}の一覧は{DAILY_PAPERS_PAGE * DAILY_PAPERS_PAGES}件まで読みました。残りがあり得ます")
        if not papers:
            if not unreadable:
                empty.append(day)
            continue
        listed = posting_time(day + "T00:00:00Z")
        # A scheduled run answers for the day after the list, whatever time it is set to.
        observed.add((date.fromisoformat(day) + timedelta(days=1 if period.clock else 0)).isoformat())
        # Sorting is stable, so ties keep the order of the list.
        top = sorted((row for row in papers if row["votes"] >= DAILY_PAPERS_VOTES), key=lambda row: -row["votes"])[:limit]
        if not top:
            (partly_low if unreadable or more else low).append(day)
        found += len(top)
        for row in top:
            text = (row["title"] + " " + row["abstract"]).lower()
            if any(term in text for term in exclude) or is_known(row["url"]):
                continue
            if not current():
                return
            # Long author lists must not push the abstract out of what Claude reads.
            authors = row["authors"]
            names = ", ".join(authors[:DAILY_PAPERS_AUTHORS]) or "不明"
            if len(authors) > DAILY_PAPERS_AUTHORS:
                names += f" ほか{len(authors) - DAILY_PAPERS_AUTHORS}人"
            heading = (f"Hugging Faceの注目の論文（{day}の一覧、取得時の賛成票 {row['votes']}）\n"
                       f"著者 {names}\nhttps://{DAILY_PAPERS_HOST}/papers/{row['number']}"
                       + (f"\n公開コード {row['code']}" if row["code"] else ""))
            now_day, clock = stamp().split()
            yield dict(url=row["url"], key=identify(row["url"]),
                       user=((authors[0] if authors else "") + (" ほか" if len(authors) > 1 else ""))[:70],
                       title=row["title"][:200], text=f"{heading}\n\n{row['abstract']}"[:32000], fullText=False,
                       posted=listed, sources=[label], date=now_day, time=clock, discovered=True)
    if read and not found and not cut:
        unmatched.add(label)
    if empty:
        weekday = any(date.fromisoformat(day).weekday() < 5 for day in empty)
        hint = "平日の0件が続くときは、配信元の形式が変わった可能性があります" if weekday else "土日は通常0件です"
        notes.append(f"論文が0件の一覧 {'、'.join(empty)}（{hint}）")
    if low:
        notes.append(f"賛成票{DAILY_PAPERS_VOTES}以上の論文がない一覧 {'、'.join(low)}")
    if partly_low:
        notes.append(f"読めた範囲に賛成票{DAILY_PAPERS_VOTES}以上の論文がない一覧 {'、'.join(partly_low)}")
