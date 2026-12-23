"""Collect subscribed feeds or public search results, then summarize changed articles."""
import hashlib
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta
from itertools import chain, zip_longest
from threading import Event
from time import monotonic
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

import cli_usage
from changelogs import changelog_pages, entry_fragment
from discovery import (ARTICLE_SITES, OFFICIAL, QUERY_LIMIT, SITES, SUMMARY_LIMIT, UsageLimitError,
                       article_path, search, summarize)
from guides import guide_pages
from guides import record as record_guides
from feeds import (CHANGELOG_SITES, DAILY_ONLY, DIRECT_ONLY, SOURCES, article_url, daily_paper_pages, feed_pages,
                   note_priority, note_tag_feeds, paper_pages, paper_spellings, paper_url, parse_feed, popular_pages,
                   read_papers, search_popular, split_popular, subscriptions)
from periods import collection_period, posting_day
from reader import (OFFICIAL_RSS, RateLimited, TemporaryConnectionError, note_url, posting_time,
                    prefer_posted, preview, stamp)
from reading import rank_article


def legacy_key(url):
    target = urlsplit(url)
    name = (target.hostname or "").removeprefix("www.")
    patterns = {"qiita.com": ("Qiita", r"/items/([a-zA-Z0-9_-]+)"),
                "x.com": ("X", r"/status/(\d+)"),
                "twitter.com": ("X", r"/status/(\d+)")}
    query = urlencode([(k, v) for k, v in parse_qsl(target.query, keep_blank_values=True)
                       if not k.startswith("utm_") and k not in ("s", "t", "ref")])
    key = urlunsplit((target.scheme, target.netloc, target.path.rstrip("/"), query, entry_fragment(url)))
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
    return legacy_key(note_url(url) or official_url(url) or paper_url(url) or url)


def known_keys(state):
    keys = set(state["removed"])
    for item in state["items"]:
        keys.add(item["key"])
        if item.get("url"):
            keys.add(identify(item["url"]))
    return keys


def seen_before(url, seen):
    if legacy_key(url) in seen or identify(url) in seen:
        return True
    paper = paper_url(url)
    if paper:
        return any(legacy_key(form) in seen for form in paper_spellings(paper))
    canonical = note_url(url) or official_url(url)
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


def retry_url(site, url):
    """Only save public article addresses, without credentials or query parameters."""
    if site not in SITES or not isinstance(url, str) or not url or len(url) > 3000:
        return ""
    try:
        target = urlsplit(url)
    except ValueError:
        return ""
    if target.scheme != "https" or target.netloc not in (SITES[site], "www." + SITES[site]):
        return ""
    if site == "note":
        return note_url(url)
    if site in ("Qiita", "Zenn"):
        return article_url(site, url)
    if site == "X":
        if not re.fullmatch(r"/(?:\w+|i/web)/status/\d+/?", target.path):
            return ""
    elif not article_path(url, site):
        return ""
    return f"https://{target.netloc}{target.path.rstrip('/')}"


def failure_reason(exc):
    if isinstance(exc, RateLimited):
        return "HTTP 429（アクセス制限）"
    if getattr(exc, "category", None):
        label = {"SSLCertVerificationError": "証明書の検証に失敗", "SSLError": "TLS接続に失敗",
                 "gaierror": "ホスト名の解決に失敗", "TimeoutError": "時間切れ",
                 "ConnectionResetError": "接続が切断された", "ConnectionRefusedError": "接続を拒否された",
                 "IncompleteRead": "本文の受信が途中で終了"}.get(exc.category, "通信エラー")
        return f"{label}（{exc.category}）"
    if isinstance(exc, TemporaryConnectionError):
        return "通信の時間切れ"
    status = re.search(r"HTTP \d{3}", str(exc))
    if status:
        return status[0]
    for word, label in (("転送", "転送先の検証に失敗"), ("本文", "公開本文が不足"),
                        ("形式", "応答形式のエラー"), ("文字コード", "文字コードのエラー")):
        if word in str(exc):
            return label
    return "公開ページの読み取りに失敗"


def article_failure(site, page, exc, retry, period):
    url = retry_url(site, page["url"])
    if not url:
        return None
    posted = page.get("posted", "")
    day = posting_day(posted)
    failure = dict(url=url, site=site, sources=page.get("sources", []), stamp=stamp(), posted=posted,
                   day=day or period.last, reason=failure_reason(exc), retry=retry)
    if site == "Qiita" and day:
        failure["qiitaPublished"] = True
    return failure


def publication(page, site):
    posted = page.get("posted", "")
    if not posted and site == "DeepSeek":
        match = re.search(r"/news/news(\d{6})/?$", urlsplit(page["url"]).path)
        if match:
            try:
                posted = datetime.strptime("20" + match[1], "%Y%m%d").date().isoformat()
            except ValueError:
                pass
    return posted if posted[:10] <= stamp()[:10] else ""


def search_queries(terms, bounds, messages):
    # Existing schedules and older tabs send a single flat list.
    groups = terms if terms and isinstance(terms[0], list) else [terms]
    if len(groups) > 3:
        raise ValueError("公開検索の語は3行までです。")
    queries = []
    for index, group in enumerate(groups, 1):
        if not isinstance(group, list) or not all(isinstance(term, str) for term in group):
            raise ValueError("公開検索の語を確認してください。")
        selected = group[:8]
        while selected and len(" OR ".join(selected) + bounds) > QUERY_LIMIT:
            selected.pop()
        if group and not selected:
            messages.append(f"公開検索の文字数上限を超えたため{index}行目を検索しませんでした。")
        elif len(selected) < len(group):
            messages.append(f"公開検索の上限により{index}行目の先頭{len(selected)}語を使用しました。")
        # Keep skipped rows in place so errors still refer to the preview's row numbers.
        queries.append((" OR ".join(selected) + bounds, selected) if selected else None)
    return queries if any(queries) else []


def validate_frequency(daily):
    rules = daily.get("searchFrequency", {})
    if not isinstance(rules, dict) or any(
        site not in daily.get("sites", []) or not isinstance(rows, list)
        or len(rows) != len(daily.get("terms", []))
        or any(value not in ("daily", "off", "月", "火", "水", "木", "金", "土", "日") for value in rows)
        for site, rows in rules.items()
    ):
        raise ValueError("日次の公開検索の頻度を取得元と行ごとに確認してください。")


def plan_search(site, settings, queries, history, period):
    today = date.fromisoformat(period.last)
    weekday = "月火水木金土日"[today.weekday()]
    modes = settings.get("searchFrequency", {}).get(site, ["daily"] * len(queries))
    plan = []
    for index, row in enumerate(queries):
        if not row:
            plan.append(None)
            continue
        query, selected = row
        mode = modes[index]
        # Match the saved public terms, not just a row number that may have changed.
        key = hashlib.sha256("\0".join(sorted(selected)).encode()).hexdigest()
        previous = next((item for run in history if run["clock"] == period.clock
                         for item in run["sites"].get(site, {}).get("searchPlan", [])
                         if item and item["key"] == key), None)
        start = period.last
        if previous:
            if previous["status"] != "成功":
                start = previous["start"]
            elif mode != "daily" or previous["mode"] != "daily":
                start = (date.fromisoformat(previous["last"]) + timedelta(days=1)).isoformat()
        scheduled = mode in ("daily", weekday)
        status = "未実行" if scheduled else ("停止" if mode == "off" else "指定曜日外")
        item = dict(key=key, mode=mode, start=start, last=period.last, status=status)
        if scheduled:
            first = max(start, (today - timedelta(days=29)).isoformat())
            window = replace(period, first=first)
            if len(query + window.search_bounds) > QUERY_LIMIT:
                # Preserve every confirmed term, including when date bounds won't fit.
                window = period
                item["tooLong"] = True
            item.update(first=window.first, bounds=window.search_bounds)
        plan.append(item)
    return plan


def interleave(groups):
    for batch in zip_longest(*groups):
        for index, item in enumerate(batch):
            if item is not None:
                yield index, item


def official_entries(site, stats=None):
    xml = preview(OFFICIAL_RSS[site], feed=True)["xml"]
    return list(parse_feed(site, xml, stats))


def rss_group(entry, terms):
    text = (entry["title"] + " " + entry["text"]).casefold()
    return next((i for i, row in enumerate(terms) if any(t.casefold() in text for t in row)), None)


def matching_rss(site, entries, terms, period):
    for entry in entries:
        if (period.contains(posting_day(entry["posted"], period.clock))
                and rss_group(entry, terms) is not None and retry_url(site, entry["url"]) == entry["url"]):
            yield entry


def supplement_rss(site, groups, terms, period, stats, rss_matches=None):
    entries = official_entries(site, stats)
    if rss_matches is not None:
        # Count matches before merging search hits or applying article limits.
        rss_matches[site] = list(dict.fromkeys(e["url"] for e in matching_rss(site, entries, terms, period)))
    # A search hit may use a localized URL or match only in the article body.
    hits = {}
    for group in groups:
        for hit in group:
            hits.setdefault(identify(hit["url"]), []).append(hit)
    additions = []
    for entry in entries:
        key = identify(entry["url"])
        posted = publication(entry, site)
        day = posting_day(posted, period.clock)
        if key in hits:
            stats["候補重複"] += 1
            for hit in hits[key]:
                if day:
                    hit["posted"] = posted
                if site == "Mistral AI":
                    # Localized links can redirect to the permalink listed in the feed.
                    hit["rssUrl"] = entry["url"]
                hit["sources"] = ["公式RSS"]
            continue
        index = rss_group(entry, terms)
        if index is None:
            stats["RSS検索語不一致"] += 1
            continue
        if day and not period.contains(day):
            stats["期間外"] += 1
            continue
        entry.update(posted=posted, sources=["公式RSS"])
        additions.append((index, entry))
        hits[key] = [entry]
    # Read recent RSS articles before older search hits can exhaust the failure limit.
    additions.sort(key=lambda pair: pair[1]["posted"])
    for index, entry in additions:
        entry["rssOnly"] = True
        groups[index].insert(0, entry)


def supplement_note(groups, feeds, period, stats, failures, current):
    # RSS insertions can change which search row reaches a shared URL first.
    hits = {}
    for group in groups:
        for hit in group:
            hits.setdefault(hit["url"], []).append(hit)
    while len(groups) <= max(index for index, _ in feeds.values()):
        groups.append([])
    additions = [[] for _ in groups]
    for url, (index, tag) in feeds.items():
        if not current():
            return False
        label = f"note タグ「{tag}」"
        try:
            entries = list(parse_feed("note", preview(url, feed=True)["xml"], stats))
        except ValueError as exc:
            failures[label, str(exc)] += 1
            if isinstance(exc, RateLimited):
                stats["アクセス制限による見送り"] += len(hits)
                return False
            continue
        for entry in entries:
            key = entry["url"]
            posted = publication(entry, "note")
            day = posting_day(posted, period.clock)
            if key in hits:
                stats["候補重複"] += 1
                for hit in hits[key]:
                    hit["posted"] = prefer_posted(hit.get("posted", ""), posted)
                    sources = hit.setdefault("sources", [])
                    if label not in sources:
                        sources.append(label)
                continue
            if day and not period.contains(day):
                stats["期間外"] += 1
                continue
            entry.update(posted=posted, sources=[label], rssOnly=True, priority=note_priority(entry))
            hits[key] = [entry]
            additions[index].append(entry)
    for group, extra in zip(groups, additions):
        group[:0] = sorted(extra, key=lambda item: (item["priority"], item["posted"]), reverse=True)
    return True


def candidates(site, queries, seen, failures, current, on_failure=None, skip_body=None, *,
               stats=None, rss_period=None, rss_matches=None, note_feeds=None, search_groups=None,
               recovered=None, plan=None):
    # Check usage limits before fetching any pages. Share deduplication across searches.
    groups, terms = [], []
    windows = {}
    for index, row in enumerate(queries, 1):
        if row is None:
            continue
        query, selected = row
        if index > 1 and not current():
            return ()
        terms.append(selected)
        entry = plan[index - 1] if plan else None
        if entry:
            if "first" not in entry:
                # RSS still matches this row even when public search is paused.
                groups.append([])
                continue
            query += entry["bounds"]
        try:
            counts = Counter()
            with cli_usage.source(site, index if selected else 0):
                hits = search(query, site, stats=counts)
            if stats is not None:
                stats.update(counts)
            if search_groups is not None:
                # Count before RSS additions and cross-row deduplication change the groups.
                search_groups[index - 1] = dict(candidates=counts["検索候補"], selected=len(hits))
            if entry:
                entry["status"] = "成功"
                for hit in hits:
                    key = identify(hit["url"])
                    windows[key] = min(windows.get(key, entry["first"]), entry["first"])
            groups.append([dict(hit, searchRow=index if selected else 0) for hit in hits])
        except UsageLimitError:
            if entry:
                entry["status"] = "中断"
            raise
        except ValueError as exc:
            if entry:
                entry["status"] = "失敗"
            stage = "検索" if len(queries) == 1 else f"検索{index}行目"
            failures[stage, str(exc)] += 1
            groups.append([])
    # A shared search hit may first be read via a row with a shorter window.
    if windows:
        for group in groups:
            for hit in group:
                hit["searchFirst"] = windows[identify(hit["url"])]
    if note_feeds:
        if not supplement_note(groups, note_feeds, rss_period, stats, failures, current):
            return ()

        # Share the body budget among rows that actually need to fetch an article.
        def needs_body(item):
            if seen_before(item["url"], seen):
                stats["削除済み"] += 1
                return False
            return not skip_body or not skip_body(item)

        groups = [[item for item in group if needs_body(item)] for group in groups]
        skip_body = None
    if rss_period and site in OFFICIAL_RSS and current():
        try:
            supplement_rss(site, groups, terms, rss_period, stats, rss_matches)
        except ValueError as exc:
            if rss_matches is not None:
                rss_matches[site] = None
            failures["公式RSS", str(exc)] += 1
            if isinstance(exc, RateLimited):
                stats["アクセス制限による見送り"] += sum(map(len, groups))
                return ()
    return article_pages(site, groups, seen, failures, current, on_failure, skip_body,
                         stats if stats is not None else Counter(), recovered)


def preview_note(url):
    canonical = note_url(url)
    if not canonical:
        raise ValueError("noteの個別記事のURLを指定してください。")
    page = preview(canonical, same_article=True)
    if note_url(page["url"]) != canonical:
        raise ValueError("記事の転送先を確認できませんでした。")
    page["url"] = canonical
    return page


def moved_to_claude_docs(site, url, target):
    return (site == "Anthropic"
            and retry_url(site, url) in {
                "https://www.anthropic.com/engineering/claude-code-best-practices",
                "https://anthropic.com/engineering/claude-code-best-practices",
            }
            and target.removesuffix("/") == "https://code.claude.com/docs/en/best-practices")


def article_pages(site, groups, seen, failures, current, on_failure, skip_body, stats, recovered):
    pending = [[] for _ in groups]
    visited = set()
    resolved = set()
    note_priorities = {}
    rss_reads = 0
    body_failures = Counter()
    for index, item in interleave(groups):
        # An unavailable batch of RSS pages must not suppress independent web hits.
        source = "RSS" if item.get("rssOnly") else "検索"
        if body_failures[source] >= 3:
            stats[source + "本文失敗による見送り"] += 1
            continue
        url = item["url"]
        if site == "note":
            valid = note_url(url)
        elif site in OFFICIAL:
            valid = article_path(url, site)
        else:
            valid = ARTICLE_PATHS[site] in urlsplit(url).path
        if not valid:
            stats["対象外URL"] += 1
            continue
        if seen_before(url, seen):
            stats["削除済み"] += 1
            continue
        if identify(url) in visited:
            stats["候補重複"] += 1
            continue
        if item.get("rssOnly") and rss_reads >= 10:
            stats["RSS候補上限"] += 1
            continue
        if not current():
            return
        visited.add(identify(url))
        if skip_body and skip_body(item):
            continue
        if item.get("rssOnly"):
            rss_reads += 1
        try:
            if item.get("sources") and site in OFFICIAL_RSS:
                if "rssUrl" in item:
                    # Keep the search URL for legacy deletion checks, but retry the URL we read.
                    url = item["rssUrl"]
                    item = dict(item, url=url)
                page = preview(retry_url(site, url) or official_url(url), same_article=True)
                page["sources"] = item["sources"]
                page["posted"] = prefer_posted(page.get("posted"), item.get("posted", ""))
            elif site == "note":
                page = preview_note(url)
                if item.get("rssOnly"):
                    note_priorities[url] = item["priority"]
                if item.get("sources"):
                    page["sources"] = item["sources"]
                    page["posted"] = prefer_posted(item.get("posted", ""), page.get("posted", ""))
            else:
                page = preview(url)
        except ValueError as exc:
            body_failures[source] += 1
            failures["本文取得", str(exc)] += 1
            if on_failure:
                retry = "RSSでは自動再試行なし" if site == "note" and item.get("sources") else "公開検索では自動再試行なし"
                on_failure(item, exc, retry)
            if "429" in str(exc):
                break
            continue
        page["date"], page["time"] = stamp().split()
        target = page["url"]
        if moved_to_claude_docs(site, url, target):
            stats["対象外URL"] += 1
            if recovered is not None:
                # Retire a previous failure for the old URL without saving the document.
                recovered.add(identify(url))
            continue
        if site in OFFICIAL and not article_path(target, site):
            body_failures[source] += 1
            failures["本文取得", "転送先が対象の公式記事ではありません。"] += 1
            if on_failure:
                on_failure(item, ValueError("転送先"), "公開検索では自動再試行なし")
            continue
        key = identify(target)
        if seen_before(target, seen):
            stats["削除済み"] += 1
            continue
        if key in resolved:
            stats["候補重複"] += 1
            continue
        resolved.add(key)
        visited.add(key)
        page["key"] = key
        page["searchRow"] = item.get("searchRow", 0)
        if "searchFirst" in item:
            page["searchFirst"] = item["searchFirst"]
        if site not in ARTICLE_SITES:
            yield page
            continue
        page["posted"] = publication(page, site)
        pending[index].append(page)
    # Keep the newest articles first within each field, even with a shared site limit.
    for group in pending:
        group.sort(key=lambda p: p["posted"], reverse=True)
        # Reorder only RSS slots so search results keep their original positions.
        if note_priorities:
            slots = [i for i, page in enumerate(group) if page["url"] in note_priorities]
            ranked = sorted((group[i] for i in slots), key=lambda p: note_priorities[p["url"]], reverse=True)
            for i, page in zip(slots, ranked):
                group[i] = page
    for _, page in interleave(pending):
        yield page


def failure_report(failures):
    return "、".join(f"{step}失敗{n}件（{reason}）" for (step, reason), n in failures.items())


def fresh_articles(site, query, state):
    failures = Counter()
    pages = candidates(site, [(query, [])], known_keys(state), failures, lambda: True)
    results = [{k: p[k] for k in ("title", "url", "key", "posted")} for p in pages]
    return {"results": results, "failure": failure_report(failures)}


def revision(item):
    return (item.get("text"), item.get("fullText"), item.get("summary"))


def update_kind(old, page):
    # Before explicit excerpt tracking, URL imports marked even full articles
    # as fullText=False. Never replace ambiguous legacy text with an excerpt.
    if not page["text"]:
        return "same"
    if not old.get("text"):
        return "summarize"
    if not page["fullText"] and not old.get("excerpt"):
        return "same"
    if page["fullText"] and old.get("fullText") is False and (old.get("excerpt") or old.get("saved")):
        return "summarize"
    if page["text"][:SUMMARY_LIMIT] != old.get("text", "")[:SUMMARY_LIMIT]:
        return "summarize"
    if page["text"] != old.get("text"):
        return "text"
    return "same"


class SummarySkipped(Exception):
    """The article became ineligible while waiting for a CLI slot."""


def summarize_batch(jobs, checkpoint, can_send):
    """Save each answer as it arrives, but report results in feed order."""
    stopped = Event()

    def run(job):
        page, change, search_row = job

        def before_send():
            if (can_send and not can_send(page["url"])) or stopped.is_set():
                raise SummarySkipped

        failure = None
        try:
            try:
                with cli_usage.source(page["s"], search_row):
                    page.update(summarize(page["text"], before_send=before_send))
            except SummarySkipped:
                return None
            except ValueError as exc:
                if isinstance(exc, UsageLimitError):
                    stopped.set()
                page["summaryFailed"] = True
                failure = exc
            finished = monotonic()
            if checkpoint:
                checkpoint(change or page, is_update=change is not None)
            return finished, failure
        except Exception:
            stopped.set()
            raise

    if len(jobs) == 1:
        return [run(jobs[0])]
    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(run, jobs))


def collect(settings, state, current, deleted=None, progress=None, *, new_only=False,
            checkpoint=None, can_send=None, period=None, check_updates=False, rss_matches=None,
            record_search_groups=False, defer_summaries=False, record_stars=None, guides=None):
    period = period or collection_period(state.get("settings", {}), hourly=new_only)
    undated, dated = {}, set()
    article_failures = {}
    recovered = set()
    started = monotonic()
    guide_delta = {}
    reports = {}
    metrics = {}
    confirmed = set()
    problems = {}
    total_summary_time = 0
    summary_count = 0
    page_count = 0
    limited_sites = set()
    failed_feeds = set()
    expanded = settings.get("expanded") is True
    search_limit = 10 if expanded or new_only else 2
    removed = set(state["removed"])
    feed_skip = known_keys(state) if new_only else removed
    existing = {identify(x["url"]): x for x in state["items"] if x.get("url")}
    # Popular repositories and new papers show today's state, so they cannot answer for a period that ended earlier.
    recent_period = not new_only and period.last >= period.closed
    processed = set()
    added, changes, messages = [], [], []
    stop_reason = None
    queries = search_queries(settings["terms"], period.search_bounds, messages)
    for index, site in enumerate(settings["sites"], 1):
        site_start = monotonic()
        count = updated = duplicates = summaries = fetched = skipped_bodies = 0
        summary_time = 0
        summary_failures = Counter()

        def notify(stage):
            if progress:
                progress(dict(site=site, index=index, total=len(settings["sites"]), stage=stage,
                              started=started, fetched=page_count, summaries=summary_count))

        notify("取得中")
        failures = Counter()
        retry_counts = Counter()
        stats = Counter()
        observed = set()
        unknown = 0
        notes, unmatched = [], set()
        # The size of each changelog at its last reading, to notice when a page stops being readable.
        listed = dict(state.get("siteStatus", {}).get(site, {}).get("listed", {}))

        def skip_body(candidate):
            nonlocal skipped_bodies
            key = identify(candidate["url"])
            old = existing.get(key)
            if new_only and old:
                skipped_bodies += 1
                return True
            if (check_updates or not old or not old.get("fullText") or old.get("excerpt")
                    or not (old.get("text") or "").strip() or key in state.get("articleFailures", {})):
                return False
            skipped_bodies += 1
            title = candidate.get("title") or old.get("title", "")
            body = (title + " " + old["text"]).lower()
            if any(t in body for t in settings["exclude"]):
                stats["除外語"] += 1
                return True
            # Keep new subscriptions and more precise timestamps without replacing saved text.
            posted = prefer_posted(old.get("posted"), candidate.get("posted", ""))
            day = posting_day(posted, period.clock)
            if candidate.get("searchFirst", period.first) <= day <= period.last:
                observed.add(day)
                dated.add(key)
                if candidate.get("sources") or posted != old.get("posted"):
                    changes.append(dict(key=old["key"], sources=candidate.get("sources", []), posted=posted))
            return True

        def on_failure(page, exc, retry):
            entry = article_failure(site, page, exc, retry, period)
            if entry:
                article_failures[identify(entry["url"])] = entry

        if not current():
            return None
        lookback_hours = 0
        search_groups = plan = None
        search_added = Counter()
        note_feeds = None
        try:
            targets = subscriptions(settings, site, recent=recent_period)
            note_feeds = note_tag_feeds(settings.get("noteTags", [])) if site == "note" else None
        except ValueError as exc:
            targets = {}
            failures["設定", str(exc)] += 1
            pages = ()
        else:
            if site in DIRECT_ONLY and not targets:
                metrics[site] = dict(outcome="対象外の期間")
                kinds = "・".join(DAILY_ONLY[key] for key, _, _ in SOURCES[site] if key in DAILY_ONLY)
                messages.append(f"{site} {kinds}は終了日が前日か当日の取得でだけ探します。")
                continue
            if site == "arXiv":
                papers, entry_count = read_papers(failures, current, failed_feeds=failed_feeds,
                                                  retry_counts=retry_counts, notes=notes)
                known = known_keys(state)
                # Without a single entry, reporting "no match" for each search would be misleading.
                pages = paper_pages(targets, papers, identify,
                                    lambda url: seen_before(url, known) or bool(deleted and deleted(url)),
                                    settings["exclude"], current, unmatched=unmatched) if entry_count else ()
            elif site == "Hugging Face":
                known = known_keys(state)
                pages = daily_paper_pages(targets, period, identify,
                                          lambda url: seen_before(url, known) or bool(deleted and deleted(url)),
                                          settings["exclude"], failures, current, observed=observed,
                                          failed_feeds=failed_feeds, retry_counts=retry_counts, notes=notes,
                                          unmatched=unmatched)
            elif site in CHANGELOG_SITES:
                pages = changelog_pages(targets, period, listed, identify,
                                        lambda url: seen_before(url, removed) or bool(deleted and deleted(url)),
                                        failures, current, failed_feeds=failed_feeds, retry_counts=retry_counts,
                                        notes=notes)
                # Guides carry no date, so hourly checks and earlier periods cannot look for them.
                if guides is not None and targets and recent_period:
                    known = known_keys(state)
                    pages = chain(pages, guide_pages(
                        site, guides, guide_delta, identify,
                        lambda url: seen_before(url, known) or bool(deleted and deleted(url)),
                        settings["exclude"], failures, current, failed_feeds=failed_feeds,
                        retry_counts=retry_counts, notes=notes))
            elif targets:
                if new_only and site == "Zenn":
                    lookback_hours = 12
                feeds, popular = split_popular(targets)
                pages = feed_pages(site, feeds, identify, feed_skip, failures, current, deleted=deleted,
                                   expanded=expanded, limited_sites=limited_sites, failed_feeds=failed_feeds,
                                   retry_counts=retry_counts, period=period, observed=observed,
                                   on_failure=on_failure, skip_body=skip_body, lookback_hours=lookback_hours)
                if popular:
                    known = known_keys(state)
                    found = search_popular(popular, failures, current, failed_feeds=failed_feeds,
                                           record_stars=record_stars)
                    pages = chain(pages, popular_pages(
                        found, identify, lambda url: seen_before(url, known) or bool(deleted and deleted(url)),
                        {x["repoId"] for x in state["items"] if "repoId" in x}, settings["exclude"], failures,
                        current, limited_sites=limited_sites))
            elif queries or note_feeds:
                if record_search_groups and queries:
                    search_groups = [None] * len(queries)
                    plan = plan_search(site, settings, queries, state.get("dailyHistory", []), period)
                    if not (note_feeds or (settings.get("officialRss") and site in OFFICIAL_RSS)
                            or any(row and "first" in row for row in plan)):
                        metrics[site] = dict(outcome="検索見送り", searchGroups=search_groups, searchPlan=plan)
                        messages.append(f"{site} 公開検索を設定に従って見送りました。")
                        continue
                try:
                    pages = candidates(site, queries, removed, failures, current,
                                       on_failure, skip_body, stats=stats,
                                       rss_period=period if note_feeds or settings.get("officialRss") is True else None,
                                       note_feeds=note_feeds, rss_matches=rss_matches,
                                       search_groups=search_groups, recovered=recovered, plan=plan)
                except UsageLimitError as exc:
                    stop_reason = str(exc)
                    failures["検索", stop_reason] += 1
                    pages = ()
            else:
                problems[site] = "検索語がないため未実行"
                metrics[site] = dict(outcome=problems[site])
                messages.append(f"{site} 検索語なしのため指定期間は未確認です。")
                continue
        save_article = checkpoint if targets or new_only else None
        jobs = []

        def flush_summaries():
            nonlocal summary_time, summaries, summary_count, stop_reason, count, updated
            notify("要約中")
            start = monotonic()
            finished = start
            answers = summarize_batch(jobs, save_article, can_send if save_article else None)
            for (page, change, _), answer in zip(jobs, answers):
                if answer is None:
                    if change is None:
                        added.remove(page)
                        count -= 1
                    else:
                        changes.remove(change)
                        updated -= 1
                    continue
                end, failure = answer
                finished = max(finished, end)
                if failure:
                    stage = "、".join(page.get("sources", [])) + " 要約"
                    summary_failures[stage.strip(), str(failure)] += 1
                    if isinstance(failure, UsageLimitError):
                        stop_reason = str(failure)
                summaries += 1
                summary_count += 1
            summary_time += finished - start
            jobs.clear()
            notify("取得中")

        for page in pages:
            search_row = page.pop("searchRow", 0)
            first = page.pop("searchFirst", period.first)
            # Popular repositories and papers arrive already selected, with exclusions applied before we add a heading.
            # Most are dated when found, which says nothing about coverage. Daily papers record the lists they read.
            discovered = page.pop("discovered", False)
            if not targets and not page["fullText"]:
                reason = "公開本文が不足しています。"
                failures["本文取得", reason] += 1
                retry = "RSSでは自動再試行なし" if note_feeds and page.get("sources") else "公開検索では自動再試行なし"
                on_failure(page, ValueError(reason), retry)
            fetched += 1
            page_count += 1
            notify("取得中")
            key = page["key"]
            if key in processed:
                stats["候補重複"] += 1
                continue
            old = existing.get(key)
            body = (page["title"] + " " + page["text"]).lower()
            if not discovered and any(t in body for t in settings["exclude"]):
                stats["除外語"] += 1
                continue
            if not current():
                return None
            if deleted and deleted(page["url"]):
                stats["削除済み"] += 1
                continue
            posted = prefer_posted(old.get("posted") if old else "", page.get("posted", ""))
            day = posting_day(posted, period.clock)
            if not day:
                window = replace(period, first=first)
                if window.excludes_date(posted, lookback_hours):
                    stats["期間外"] += 1
                    continue
                unknown += 1
                if not old:
                    undated[key] = dict(s=site, title=page["title"], url=page["url"], posted=posted)
                continue
            dated.add(key)
            if not discovered:
                observed.add(day)
            if not discovered and not first <= day <= period.last and not period.in_lookback(posted, lookback_hours):
                stats["期間外"] += 1
                continue
            if not old and not targets and count >= search_limit:
                stats["登録上限"] += 1
                continue
            if page["fullText"]:
                recovered.add(key)
            processed.add(key)
            change = None
            if old:
                change = dict(key=old["key"], sources=page.get("sources", []), posted=page.get("posted", ""))
                changes.append(change)
                kind = update_kind(old, page)
                if kind == "text":
                    change.update(before=revision(old), text=page["text"])
                    updated += 1
                    if targets and checkpoint:
                        checkpoint(change, is_update=True)
                    continue
                if kind == "same":
                    duplicates += 1
                    continue
            else:
                page.update(history=[], saved=[], star=False)
                page.setdefault("user", "")
            page.update(s=site, summary="", tags=[], summaryFailed=False,
                        excerpt=bool(page["text"]) and not page["fullText"])
            if old:
                change.update(before=revision(old), page=page)
                updated += 1
            else:
                added.append(page)
                count += 1
                if plan and search_row:
                    search_added["both" if page.get("sources") else "only"] += 1
            if defer_summaries and page["text"].strip():
                # The search group stays with the queued input, never in the saved article.
                page["queueRow"] = search_row
            elif not defer_summaries and page["text"]:
                jobs.append((page, change, search_row))
                if not save_article or len(jobs) == 2:
                    flush_summaries()
            elif save_article:
                save_article(change or page, is_update=change is not None)
            if stop_reason:
                break
        if jobs:
            flush_summaries()
        elapsed = monotonic() - site_start
        total_summary_time += summary_time
        reason = failure_report(failures)
        outcome = "中断" if stop_reason else ("取得失敗" if reason else "取得成功")
        retry_details = (f"・再試行{retry_counts['attempted']}件・うち回復{retry_counts['recovered']}件"
                         if targets else "")
        details = (f"取得{fetched}件（新着{count}件・更新{updated}件・重複{duplicates}件）"
                   f"・本文取得を省略{skipped_bodies}件"
                   f"・取得失敗{failures.total()}件{retry_details}")
        if not defer_summaries:
            details += (f"・要約{summaries}件（失敗{summary_failures.total()}件）"
                        f"・取得等{elapsed - summary_time:.1f}秒・要約{summary_time:.1f}秒")
        if site in DIRECT_ONLY and targets:
            counts = Counter(label for item in added if item["s"] == site for label in item["sources"])
            no_match = "（読めた範囲に該当なし）" if failures else "（該当なし）"
            details += "・" + "、".join(f"{label} 新着{counts[label]}件" + (no_match if label in unmatched else "")
                                    for label, _ in targets.values())
            details += "".join("・" + note for note in notes)
            if new_guides := sum(item["s"] == site and bool(item.get("found")) for item in added):
                details += f"・使い方ガイド 新着{new_guides}件"
            if site == "GitHub" and not new_only and not recent_period and any(
                    f["kind"] == "githubPopular" for f in settings["feeds"]):
                details += "・人気リポジトリは対象外の期間のため見送り"
        if targets and lookback_hours:
            late = sum(period.in_lookback(item["posted"], lookback_hours)
                       for item in added if item["s"] == site)
            details += f"・新着のうち期間開始前{lookback_hours}時間の補完{late}件"
        if targets and stats["期間外"]:
            details += f"・期間外{stats['期間外']}件"
        if not targets and stats:
            details += "・" + "・".join(f"{label}{n}件" for label, n in stats.items()
                                      if n or label in ("検索候補", "RSS候補"))
        scope = "配信" if targets or new_only else "検索結果"
        if note_feeds or (site in OFFICIAL_RSS and settings.get("officialRss")):
            searched = any(search_groups) if plan else bool(queries)
            scope = "検索結果と配信" if searched else "配信"
        details += (f"・投稿時刻不明{unknown}件・{period.coverage(observed)}"
                    f"（{scope}と件数上限の範囲内。確認した日にも未取得の記事があり得ます）")
        errors = "、".join(filter(None, (reason, failure_report(summary_failures))))
        confirmed.update(day for day in observed if period.contains(day))
        if errors or stop_reason:
            problems[site] = errors or stop_reason
        reports[site] = dict(stamp=stamp(), success=not failures and not stop_reason,
                             outcome=outcome, errors=errors, details=details)
        if listed:
            reports[site]["listed"] = listed
        metrics[site] = dict(outcome=outcome, fetched=fetched, added=count, updated=updated,
                             duplicates=duplicates, skippedBodies=skipped_bodies, unknown=unknown,
                             failures=failures.total(), summaries=summaries,
                             summaryFailures=summary_failures.total(), stats=dict(stats))
        if search_groups is not None:
            metrics[site]["searchGroups"] = search_groups
            metrics[site]["searchPlan"] = plan
            if any(search_groups):
                incomplete = any(stage.startswith(("公式RSS", "note タグ")) for stage, _ in failures)
                metrics[site]["searchAdded"] = dict(only=search_added["only"], both=search_added["both"],
                                                    incomplete=incomplete)
        if not defer_summaries:
            messages.append(f"{site} {outcome}　{details}" + (f"　{errors}" if errors else ""))
        if stop_reason:
            for skipped in settings["sites"][index:]:
                problems[skipped] = "中断のため未実行"
                metrics[skipped] = dict(outcome=problems[skipped])
                messages.append(f"{skipped} 中断のため指定期間は未確認です。")
            break
    record_guides(guide_delta, [item["url"] for item in added if item.get("found")])
    elapsed = monotonic() - started
    totals = (f"取得{page_count}件・要約{summary_count}件・計{elapsed:.1f}秒"
              f"（取得等{elapsed - total_summary_time:.1f}秒・要約{total_summary_time:.1f}秒）")
    if defer_summaries:
        totals = f"取得{page_count}件・取得等{elapsed:.1f}秒"
    past = 0
    if period.historical:
        past = sum(posting_day(item["posted"], period.clock) < period.closed for item in added)
    kind = "新着確認" if new_only else "通常取得"
    counts = f"{kind} 追加{len(added) - past}件"
    if period.historical:
        counts += f"・過去記事 追加{past}件"
    totals = f"{counts}　{period.label}　" + totals
    return {"items": added, "changes": changes, "guides": guide_delta, "undated": undated, "dated": sorted(dated),
            "articleFailures": article_failures, "recovered": sorted(recovered),
            "calendar": dict(first=period.first, last=period.last, clock=period.clock, closed=period.closed,
                             observed=sorted(confirmed), problems=problems, sources=settings["sites"],
                             fetched=page_count),
            "message": " / ".join([totals, *messages]),
            "stamp": stamp(), "stopReason": stop_reason, "sites": reports, "metrics": metrics,
            "limitedSites": sorted(limited_sites), "failedFeeds": sorted(failed_feeds)}


def summarize_ranked(result, reading, slots, checkpoint, can_send, progress):
    """Resume only queued inputs. Reserved inputs count even if their reply was lost."""
    metrics, reports = result["metrics"], result["sites"]
    jobs = []
    for site in reports:
        metrics[site].update(held=0, interrupted=0)
    for entry in result["items"] + result["changes"]:
        page = entry.get("page", entry)
        if "queueRow" in page:
            jobs.append((page, entry if page is not entry else None, page.pop("queueRow")))
        elif page.get("summaryHold") == "interrupted":
            metrics[page["s"]]["interrupted"] += 1
        elif page.get("summary") or page.get("summaryFailed"):
            counts = metrics[page["s"]]
            counts["summaries"] += 1
            counts["summaryFailures"] += int(page["summaryFailed"])
            if page.get("summaryStop"):
                result["stopReason"] = page.pop("summaryStop")

    def order(job):
        page = job[0]
        # A guide is dated when found, which must not put it ahead of articles with the same score.
        return rank_article(page, reading)["score"], not page.get("found"), posting_time(page.get("posted", ""))

    jobs.sort(key=order, reverse=True)
    started = monotonic()
    sites = result["calendar"]["sources"]
    for index, (page, change, row) in enumerate(jobs):
        site = page["s"]
        counts = metrics[site]
        if slots is not None and index >= slots:
            page["summaryHold"] = "updated" if change else "limit"
            counts["held"] += 1
            continue
        page["summaryHold"] = "interrupted"
        if result["stopReason"] or not can_send(page["url"]):
            counts["interrupted"] += 1
            continue
        if not checkpoint(change or page, is_update=change is not None, reserve=True):
            counts["interrupted"] += 1
            continue
        progress(dict(site=site, index=sites.index(site) + 1, total=len(sites), stage="要約中",
                      started=started, fetched=result["calendar"]["fetched"],
                      summaries=sum(m.get("summaries", 0) for m in metrics.values())))
        del page["summaryHold"]
        answer, = summarize_batch([(page, change, row)], None, can_send)
        if answer is None:
            page["summaryHold"] = "interrupted"
            counts["interrupted"] += 1
            continue
        counts["summaries"] += 1
        _, failure = answer
        if failure:
            counts["summaryFailures"] += 1
            if isinstance(failure, UsageLimitError):
                page["summaryStop"] = result["stopReason"] = str(failure)
        checkpoint(change or page, is_update=change is not None)
        page.pop("summaryStop", None)

    total = sum(m.get("summaries", 0) for m in metrics.values())
    totals, separator, details = result["message"].partition(" / ")
    result["message"] = f"{totals}・要約{total}件{separator}{details}"
    for site, report in reports.items():
        counts = metrics[site]
        report["details"] += (f"・要約{counts['summaries']}件（失敗{counts['summaryFailures']}件）"
                              f"・上限で保留{counts['held']}件・中断{counts['interrupted']}件")
        if counts["summaryFailures"] or counts["interrupted"]:
            reason = result["stopReason"] or ("要約を中断しました。" if counts["interrupted"] else "要約に失敗しました。")
            report["errors"] = "、".join(filter(None, (report["errors"], reason)))
            result["calendar"]["problems"][site] = report["errors"]
            if result["stopReason"] or counts["interrupted"]:
                report.update(success=False, outcome="中断")
                counts["outcome"] = "中断"
        result["message"] += f" / {site} {report['outcome']}　{report['details']}"
        if report["errors"]:
            result["message"] += "　" + report["errors"]
