"""New official guides, found by comparing each site's page list with the pages recorded before."""

import hashlib
import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from urllib.parse import urljoin

from changelogs import PAGE_TIMEOUTS, TEXT_LIMIT, retry_once, unlink
from reader import (
    GUIDE_LISTS,
    RateLimited,
    TemporaryConnectionError,
    posting_time,
    preview,
    stamp,
)

# Guides opened in one run, for each source.
PAGE_LIMIT = 20
# A list that stays this small for this many days in a row is accepted as the new size.
SHRINK_DAYS = 3
# A guide that could not be read on this many days is given up. Some listed pages have no Markdown version.
UNREADABLE_DAYS = 3
SEGMENT = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
PATH = rf"{SEGMENT}(?:/{SEGMENT})*"
# Only these paths count as guides. API references, changelogs, adverts and galleries stay out.
GUIDE_PATHS = {
    "Claude API": re.compile(
        r"https://platform\.claude\.com/docs/en/(?:build-with-claude|agents-and-tools|managed-agents|models"
        rf"|about-claude|test-and-evaluate|manage-claude|cli-sdks-libraries)/{PATH}"
    ),
    "Claude Code": re.compile(
        rf"https://code\.claude\.com/docs/en/(?!changelog$){PATH}"
    ),
    "OpenAI API": re.compile(
        r"https://developers\.openai\.com/(?:api/docs/(?!(?:changelog|deprecations|pricing)$)"
        rf"|api/training/|cookbook/(?:examples|articles)/|plugins/(?:build|guides|deploy|concepts)/){PATH}"
    ),
    "Codex・ChatGPT": re.compile(
        rf"https://learn\.chatgpt\.com/(?:docs/(?!changelog$)|use-cases/(?!collections(?:/|$))|guides/){PATH}"
    ),
}


@dataclass(frozen=True)
class PageList:
    product: str
    label: str


SITE_LISTS = {
    "Claude Docs": {
        "https://platform.claude.com/llms.txt": PageList(
            "Claude API", "Claude APIのページ一覧"
        ),
        "https://code.claude.com/docs/llms.txt": PageList(
            "Claude Code", "Claude Codeのページ一覧"
        ),
    },
    "OpenAI Docs": {
        "https://developers.openai.com/api/docs/llms.txt": PageList(
            "OpenAI API", "OpenAI APIのllms.txt"
        ),
        "https://developers.openai.com/sitemap-0.xml": PageList(
            "OpenAI API", "OpenAI APIのsitemap"
        ),
        "https://learn.chatgpt.com/docs/llms.txt": PageList(
            "Codex・ChatGPT", "Codex・ChatGPTのllms.txt"
        ),
        "https://learn.chatgpt.com/chatgpt-sitemap-0.xml": PageList(
            "Codex・ChatGPT", "Codex・ChatGPTのsitemap"
        ),
    },
}
assert {url for lists in SITE_LISTS.values() for url in lists} == set(GUIDE_LISTS)


def listed_pages(url: str, text: str) -> set[str]:
    """Return the guides in a page list, without ".md", queries or a trailing slash."""
    if url.endswith(".xml"):
        links = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", text)
    else:
        links = re.findall(r"\]\(([^()\s]+)\)", text)
    pattern = GUIDE_PATHS[
        next(lists[url].product for lists in SITE_LISTS.values() if url in lists)
    ]
    pages = set()
    for link in links:
        page = urljoin(url, link).split("#")[0].split("?")[0].rstrip("/")
        page = page.removesuffix(".md")
        if pattern.fullmatch(page) and not page.endswith(".txt"):
            pages.add(page)
    return pages


def smaller_days(previous: dict, pages: set[str], today: str) -> dict:
    """Count the days in a row on which the same shrunken list was read."""
    digest = hashlib.sha256("\n".join(sorted(pages)).encode()).hexdigest()
    old = previous.get("smaller") or {}
    days = old.get("days", []) if old.get("digest") == digest else []
    yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    if not days or days[-1] < yesterday:
        days = [today]
    elif days[-1] != today:
        days = [*days, today]
    return dict(digest=digest, days=days)


def compare_lists(
    site: str,
    records: dict[str, dict],
    delta: dict[str, dict],
    failures: Counter,
    failed_feeds: set[str],
    retry_counts: Counter,
    notes: list[str],
) -> dict[str, str]:
    """Return the guides no list has recorded, each with its product. Note the changes to save in `delta`."""
    recorded = {page for record in records.values() for page in record.get("pages", [])}
    found = {}
    today = stamp()[:10]
    for url, source in SITE_LISTS[site].items():
        try:
            text = retry_once(lambda: preview(url, feed=True), retry_counts)[
                "changelog"
            ]
            pages = listed_pages(url, text)
            if not pages:
                raise ValueError("ガイドを1件も読み取れませんでした。")
        except ValueError as exc:
            failed_feeds.add(url)
            failures[source.label, str(exc)] += 1
            continue
        previous = records.get(url)
        if previous is None:
            delta[url] = dict(add=sorted(pages), count=len(pages), current=[])
            notes.append(f"{source.label} 記録{len(pages)}件（初回のため記録のみ）")
            continue
        if len(pages) * 2 < previous["count"]:
            smaller = smaller_days(previous, pages, today)
            if len(smaller["days"]) < SHRINK_DAYS:
                delta[url] = dict(add=[], smaller=smaller, current=[])
                failed_feeds.add(url)
                failures[
                    source.label,
                    f"ページが前回の{previous['count']}件から{len(pages)}件に減りました。記録は変えていません。",
                ] += 1
                continue
            delta[url] = dict(add=sorted(pages), count=len(pages), current=[])
            notes.append(
                f"{source.label} {SHRINK_DAYS}日続いたため{len(pages)}件を新しい記録にしました"
            )
            continue
        delta[url] = dict(add=[], count=len(pages), current=sorted(pages))
        notes.append(f"{source.label} 掲載{len(pages)}件（記録{len(previous['pages'])}件）")
        for page in pages - recorded:
            found[page] = source.product
    return found


def record(delta: dict[str, dict], pages: list[str]) -> None:
    """Record pages in every list that has them, so that they are not reported again."""
    for change in delta.values():
        known = set(pages).intersection(change["current"])
        change["add"] = sorted(known.union(change["add"]))


def give_up(page: str, records: dict[str, dict], delta: dict[str, dict]) -> bool:
    """Count today as a day on which the page could not be read. Record the page after too many."""
    days = {stamp()[:10]}
    for row in records.values():
        days.update(row.get("unreadable", {}).get(page, []))
    if len(days) >= UNREADABLE_DAYS:
        record(delta, [page])
        return True
    for change in delta.values():
        if page in change["current"]:
            change["unreadable"] = {
                **change.get("unreadable", {}),
                page: sorted(days),
            }
    return False


def read_guide(url: str, retry_counts: Counter) -> tuple[str, str]:
    """Return the title and the text of a guide."""
    markdown = retry_once(lambda: preview(url + ".md", feed=True), retry_counts)[
        "changelog"
    ]
    front = re.match(r"---\n(.*?)\n---\n", markdown, re.DOTALL)
    body = markdown[front.end() :] if front else markdown
    body = re.sub(
        r"^> For the complete documentation index.*$", "", body, flags=re.MULTILINE
    )
    # Code blocks have "#" comments, which are not headings.
    prose = re.sub(r"^ *(```|~~~).*?^ *\1", "", body, flags=re.MULTILINE | re.DOTALL)
    heading = re.search(r"^# (.+)$", prose, re.MULTILINE)
    named = re.search(r"^title: *[\"']?(.+?)[\"']?$", front[1], re.M) if front else None
    title = (
        named[1] if named else heading[1] if heading else url.rsplit("/", 1)[1]
    ).strip()
    text = unlink(body)
    if len(text) < 30:
        raise ValueError("公開本文が不足しています。")
    return unlink(title), text


def guide_pages(
    site: str,
    records: dict[str, dict],
    delta: dict[str, dict],
    identify: Callable[[str], str],
    is_known: Callable[[str], bool],
    exclude: list[str],
    failures: Counter,
    current: Callable[[], bool],
    *,
    failed_feeds: set[str],
    retry_counts: Counter,
    notes: list[str],
) -> Iterator[dict]:
    """Yield the new guides. A page enters the record only once saved, so a failed one is new next time."""
    found = compare_lists(
        site, records, delta, failures, failed_feeds, retry_counts, notes
    )
    known = [page for page in found if is_known(page)]
    record(delta, known)
    wanted = sorted(found.keys() - set(known))
    if len(wanted) > PAGE_LIMIT:
        notes.append(f"新しいガイド 上限のため{len(wanted) - PAGE_LIMIT}件を次回以降へ")
    timeouts = 0
    for page in wanted[:PAGE_LIMIT]:
        if not current():
            return
        label = f"{found[page]}のガイド"
        try:
            title, text = read_guide(page, retry_counts)
        except ValueError as exc:
            failures[f"{label} 本文取得", str(exc)] += 1
            timeouts = timeouts + 1 if isinstance(exc, TemporaryConnectionError) else 0
            if isinstance(exc, RateLimited) or timeouts >= PAGE_TIMEOUTS:
                return
            if not timeouts and give_up(page, records, delta):
                notes.append(f"{page} {UNREADABLE_DAYS}日読めなかったため対象から外しました")
            continue
        timeouts = 0
        if any(term in f"{title} {text}".lower() for term in exclude):
            record(delta, [page])
            continue
        day, clock = stamp().split()
        yield dict(
            url=page,
            key=identify(page),
            user=found[page],
            title=title[:200],
            text=text[:TEXT_LIMIT],
            fullText=True,
            # The lists carry no publication date, so this is when the page was found.
            posted=posting_time(f"{day}T{clock}:00+09:00"),
            found=True,
            discovered=True,
            sources=[label],
            date=day,
            time=clock,
        )
