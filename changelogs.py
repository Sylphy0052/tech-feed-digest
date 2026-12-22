"""Official changelogs of Anthropic and OpenAI. Each date, version or feed item becomes one article."""

import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from xml.etree import ElementTree

from periods import Period, posting_day
from reader import (
    CLAUDE_UPDATE,
    RateLimited,
    TemporaryConnectionError,
    posting_time,
    preview,
    stamp,
)

TEXT_LIMIT = 32000
# The morning run rereads this many days, to catch late announcements and later additions.
REREAD_DAYS = 7
# Stop opening article pages after this many connection failures in a row.
PAGE_TIMEOUTS = 2
MONTHS = (
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
)
MONTH_NAME = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
    r"|Sept?(?:ember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
# A heading that mentions a month, a year or a numeric date is meant as a date, even in a form we cannot read.
DATE_LIKE = re.compile(rf"\b{MONTH_NAME}\b|\d{{4}}|\d/\d")
# The same for a month heading, which names both a month and a year.
MONTH_LIKE = re.compile(
    rf"\b{MONTH_NAME}\b.*\d{{4}}|\d{{4}}.*\b{MONTH_NAME}\b|\b\d{{4}}[-/.]\d"
)
CODEX_LINK = re.compile(
    r"https://(?:developers\.openai\.com/codex|learn\.chatgpt\.com/docs)/changelog/?#([\w.-]{1,200})",
    re.ASCII,
)
# Entries on these pages differ only in the part after "#", so it must count as part of their identity.
ENTRY_PAGES = {
    "https://platform.claude.com/docs/en/release-notes/overview",
    "https://code.claude.com/docs/en/changelog",
    "https://developers.openai.com/api/docs/changelog",
    "https://learn.chatgpt.com/docs/changelog",
    "https://help.openai.com/en/articles/9624314-model-release-notes",
    "https://help.openai.com/en/articles/6825453-chatgpt-release-notes",
}


def entry_fragment(url: str) -> str:
    """Return the part after "#" when it tells changelog entries apart."""
    page, _, fragment = url.partition("#")
    return fragment if page in ENTRY_PAGES else ""


def parse_day(text: str) -> date | None:
    match = re.fullmatch(
        r"([A-Z][a-z]{2,8})\.? (\d{1,2})(?:st|nd|rd|th)?,? (\d{4})", text.strip()
    )
    if not match or match[1][:3].lower() not in MONTHS:
        return None
    try:
        return date(
            int(match[3]), MONTHS.index(match[1][:3].lower()) + 1, int(match[2])
        )
    except ValueError:
        return None


def midnight(day: date) -> str:
    """Sources with only a date get a fixed time. Midnight UTC keeps the same date in Japan."""
    return posting_time(f"{day.isoformat()}T00:00:00Z")


def unlink(markdown: str) -> str:
    """Drop link targets, which would use up what the summary can read."""
    return re.sub(r"\[([^\[\]]*)\]\([^()\s]*\)", r"\1", markdown).strip()


class PlainText(HTMLParser):
    """Convert HTML to text, marking headings and list items the way Markdown does."""

    BREAKS = {"p", "div", "br", "tr", "pre", "ul", "ol", "table", "section"}
    MARKS = {"h1": "# ", "h2": "## ", "h3": "### ", "h4": "#### ", "li": "- "}
    IGNORED = {"script", "style", "svg", "button", "noscript", "template"}

    def __init__(self, root: str = "") -> None:
        super().__init__()
        self.root = root
        self.depth = 0
        self.ignored = ""
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.ignored:
            return
        if tag == self.root:
            self.depth += 1
        if tag in self.IGNORED:
            self.ignored = tag
        elif tag in self.MARKS:
            self.parts.append("\n" + self.MARKS[tag] if self.inside else "")
        elif tag in self.BREAKS and self.inside:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self.ignored:
            if tag == self.ignored:
                self.ignored = ""
            return
        if self.inside and (tag in self.MARKS or tag in self.BREAKS):
            self.parts.append("\n")
        if tag == self.root:
            self.depth -= 1

    def handle_data(self, data: str) -> None:
        if self.inside and not self.ignored:
            self.parts.append(re.sub(r"\s+", " ", data))

    @property
    def inside(self) -> bool:
        return not self.root or self.depth > 0

    def text(self) -> str:
        # A list item often wraps its text in a paragraph. Keep the mark on the same line.
        joined = re.sub(r"\n(#+|-) *\n+", r"\n\1 ", "".join(self.parts))
        return "\n".join(
            line.strip() for line in joined.splitlines() if line.strip(" #-")
        )


def plain_text(html: str, root: str = "") -> str:
    parser = PlainText(root)
    parser.feed(html)
    parser.close()
    return parser.text()


def feed_text(content: str) -> str:
    """Codex entries are HTML for releases and Markdown for everything else."""
    return plain_text(content) if content.lstrip().startswith("<") else unlink(content)


def dated_sections(text: str, heading: str) -> tuple[dict[date, str], list[str]]:
    """Split at headings that are a date, joining the sections of one day in page order.

    Also return the headings meant as a date but unreadable. Their text belongs to no known day, so it is dropped.
    """
    sections: dict[date, list[str]] = {}
    unreadable: list[str] = []
    lines: list[str] | None = None
    for line in text.splitlines():
        day = (
            parse_day(line.removeprefix(heading)) if line.startswith(heading) else None
        )
        if day:
            lines = sections.setdefault(day, [])
            if lines:
                lines.append("")
        elif line.startswith(heading) and DATE_LIKE.search(line):
            unreadable.append(line.removeprefix(heading))
            lines = None
        elif lines is not None:
            lines.append(line)
    return {
        day: "\n".join(lines).strip() for day, lines in sections.items()
    }, unreadable


def day_entries(
    product: str,
    page: str,
    dated: tuple[dict[date, str], list[str]],
    anchor: Callable[[date], str] = date.isoformat,
) -> Iterator[dict]:
    sections, unreadable = dated
    for heading in unreadable:
        yield dict(url="", title=heading, posted="", text="", name="")
    for day, text in sections.items():
        topics = re.findall(r"^## (.+)$", text, re.MULTILINE)
        title = f"{product} {day.year}年{day.month}月{day.day}日の更新"
        if topics:
            title += (
                "："
                + topics[0]
                + (f" ほか{len(topics) - 1}件" if len(topics) > 1 else "")
            )
        yield dict(
            url=f"{page}#{anchor(day)}",
            title=title,
            posted=midnight(day),
            text=text,
            name=day.isoformat(),
        )


def claude_api(text: str) -> Iterator[dict]:
    def anchor(day: date) -> str:
        return f"{day:%B}-{day.day}-{day.year}".lower()

    yield from day_entries(
        "Claude API",
        "https://platform.claude.com/docs/en/release-notes/overview",
        dated_sections(unlink(text), "### "),
        anchor,
    )


def claude_code(text: str) -> Iterator[dict]:
    # Split at any heading that starts like a version, so an unknown form never joins the version above it.
    parts = re.split(
        r"^\*\*(v?\d+(?:\.\d+){2,}[^*\n]*)\*\*[ \t]*$", text, flags=re.MULTILINE
    )
    for version, body in zip(parts[1::2], parts[2::2]):
        first, _, rest = body.strip().partition("\n")
        day = parse_day(first)
        known = re.fullmatch(r"[\d.]+", version)
        yield dict(
            url="https://code.claude.com/docs/en/changelog#" + version.replace(".", "-")
            if known
            else "",
            title=f"Claude Code {version}",
            posted=midnight(day) if day else "",
            text=unlink(rest),
            name=version,
        )


def openai_api(text: str) -> Iterator[dict]:
    # Days carry no year, so take it from the month heading above. Undated highlights come before the first month.
    lines, year = [], ""
    for line in text.splitlines():
        month = re.fullmatch(r"### [A-Z][a-z]+,? (\d{4})", line)
        if month:
            year = month[1]
        elif line.startswith("### ") and MONTH_LIKE.search(line):
            # Without a readable month, the days below would get the year of the month above.
            # Pass the heading on as an unreadable day, so it is reported and ends the day above.
            year = ""
            lines.append("#" + line)
        else:
            # A day without a year stays unreadable, and is reported as such.
            day = re.fullmatch(
                rf"#### ({MONTH_NAME}\.? \d{{1,2}})(?:st|nd|rd|th)?", line
            )
            lines.append(f"#### {day[1]}, {year}" if day and year else line)
    yield from day_entries(
        "OpenAI API",
        "https://developers.openai.com/api/docs/changelog",
        dated_sections(unlink("\n".join(lines)), "#### "),
    )


def help_center(product: str, page: str) -> Callable[[str], Iterator[dict]]:
    def parse(html: str) -> Iterator[dict]:
        yield from day_entries(
            product, page, dated_sections(plain_text(html, "article"), "# ")
        )

    return parse


def feed_items(xml: str) -> Iterator[dict]:
    # Reject DTDs before the XML parser can expand entities.
    if re.search(r"<!DOCTYPE|<!ENTITY", xml, re.IGNORECASE):
        raise ValueError("外部定義のあるフィードは扱えません。")
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError as exc:
        raise ValueError("フィードのXMLを読めませんでした。") from exc
    for item in root.iterfind("channel/item"):
        try:
            posted = posting_time(
                parsedate_to_datetime(item.findtext("pubDate") or "").isoformat()
            )
        except (ValueError, TypeError, OverflowError):
            posted = ""
        yield dict(
            url=(item.findtext("link") or "").strip(),
            title=(item.findtext("title") or "").strip(),
            # A time without a zone names no certain day, so treat it as unreadable.
            posted=posted if posting_day(posted) else "",
            content=item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded")
            or "",
        )


def claude_apps(xml: str) -> Iterator[dict]:
    # The feed has no text. The article page is read later, and only for entries in the period.
    for item in feed_items(xml):
        url = item["url"] if CLAUDE_UPDATE.fullmatch(item["url"]) else ""
        yield dict(
            url=url,
            title=item["title"],
            posted=item["posted"],
            text="",
            name=item["posted"][:10],
        )


def codex(xml: str) -> Iterator[dict]:
    for item in feed_items(xml):
        link = CODEX_LINK.fullmatch(item["url"])
        yield dict(
            url="https://learn.chatgpt.com/docs/changelog#" + link[1] if link else "",
            title=item["title"],
            posted=item["posted"],
            text=feed_text(item["content"]),
            name=item["posted"][:10],
        )


@dataclass(frozen=True)
class Changelog:
    label: str
    product: str
    parse: Callable[[str], Iterator[dict]]


MODEL_NOTES = "https://help.openai.com/en/articles/9624314-model-release-notes"
CHATGPT_NOTES = "https://help.openai.com/en/articles/6825453-chatgpt-release-notes"
KINDS = {
    "claudeDocs": {
        "https://platform.claude.com/docs/en/release-notes/overview.md": Changelog(
            "Claude APIの更新履歴", "Claude API", claude_api
        ),
        "https://code.claude.com/docs/en/changelog.md": Changelog(
            "Claude Codeの更新履歴", "Claude Code", claude_code
        ),
        "https://claude.com/changelog/rss.xml": Changelog(
            "Claudeアプリの更新履歴", "Claudeアプリ", claude_apps
        ),
    },
    "openaiDocs": {
        "https://developers.openai.com/api/docs/changelog.md": Changelog(
            "OpenAI APIの更新履歴", "OpenAI API", openai_api
        ),
        "https://learn.chatgpt.com/docs/changelog/rss.xml": Changelog(
            "Codexの更新履歴", "Codex", codex
        ),
        MODEL_NOTES: Changelog(
            "OpenAIモデルのリリースノート",
            "OpenAIモデル",
            help_center("OpenAIモデル", MODEL_NOTES),
        ),
        CHATGPT_NOTES: Changelog(
            "ChatGPTのリリースノート", "ChatGPT", help_center("ChatGPT", CHATGPT_NOTES)
        ),
    },
}
SOURCES_BY_URL = {
    url: source for sources in KINDS.values() for url, source in sources.items()
}


def retry_once(read: Callable[[], dict], retry_counts: Counter) -> dict:
    try:
        return read()
    except TemporaryConnectionError:
        retry_counts["attempted"] += 1
        result = read()
        retry_counts["recovered"] += 1
        return result


def read_changelog(url: str, retry_counts: Counter) -> tuple[list[dict], int]:
    """Return the usable entries and the number of those without a readable date or address."""
    source = SOURCES_BY_URL[url]
    rows = list(
        source.parse(
            retry_once(lambda: preview(url, feed=True), retry_counts)["changelog"]
        )
    )
    entries = [row for row in rows if row["url"] and row["posted"]]
    if not entries:
        raise ValueError(
            "記事を1件も読み取れませんでした。ページの形式が変わった可能性があります。"
        )
    return entries, len(rows) - len(entries)


def first_day(period: Period) -> str:
    """The scheduled run covers one day. Extend it, but leave a period chosen by hand as it is."""
    if period.clock and period.first == period.last == period.closed:
        return (
            date.fromisoformat(period.last) - timedelta(days=REREAD_DAYS - 1)
        ).isoformat()
    return period.first


def read_update(entry: dict, retry_counts: Counter) -> dict:
    body = retry_once(
        lambda: preview(entry["url"], check_length=True, same_article=True),
        retry_counts,
    )
    if body["url"] != entry["url"]:
        raise ValueError("記事の転送先を確認できませんでした。")
    return dict(text=body["text"], fullText=body["fullText"])


def changelog_pages(
    targets: dict[str, tuple[str, int]],
    period: Period,
    listed: dict[str, int],
    identify: Callable[[str], str],
    is_removed: Callable[[str], bool],
    failures: Counter,
    current: Callable[[], bool],
    *,
    failed_feeds: set[str],
    retry_counts: Counter,
    notes: list[str],
) -> Iterator[dict]:
    """Yield the entries in the period. `listed` holds the size of each changelog at its last reading and is updated."""
    first = first_day(period)
    for url, (label, limit) in targets.items():
        if not current():
            return
        try:
            entries, unreadable = read_changelog(url, retry_counts)
        except ValueError as exc:
            failed_feeds.add(url)
            failures[label, str(exc)] += 1
            continue
        if unreadable:
            failures[label, "日付かURLを読み取れない記事を飛ばしました。"] += unreadable
        previous = listed.get(url, 0)
        if len(entries) * 2 < previous:
            # What could be read is still valid, so keep it and only report the drop.
            failed_feeds.add(url)
            failures[
                label,
                f"記事が前回の{previous}件から{len(entries)}件に減りました。ページの形式が変わった可能性があります。",
            ] += 1
        listed[url] = len(entries)
        entries.sort(key=lambda entry: entry["posted"], reverse=True)
        notes.append(f"{label} 掲載{len(entries)}件（最新 {entries[0]['name']}）")
        wanted = [
            entry
            for entry in entries
            if first <= posting_day(entry["posted"], period.clock) <= period.last
        ]
        if len(wanted) > limit:
            notes.append(f"{label} 件数上限のため古い{len(wanted) - limit}件を見送り")
        timeouts, skip_reason = 0, ""
        for entry in wanted[:limit]:
            if not current():
                return
            if is_removed(entry["url"]):
                continue
            text, full = entry["text"], bool(entry["text"])
            try:
                if CLAUDE_UPDATE.fullmatch(entry["url"]):
                    if skip_reason:
                        raise ValueError(skip_reason)
                    body = read_update(entry, retry_counts)
                    text, full = body["text"], body["fullText"]
                    timeouts = 0
                if not full:
                    raise ValueError("公開本文が不足しています。")
            except ValueError as exc:
                failures[f"{label} 本文取得", str(exc)] += 1
                is_timeout = isinstance(exc, TemporaryConnectionError)
                timeouts = timeouts + 1 if is_timeout else 0
                if isinstance(exc, RateLimited):
                    skip_reason = "アクセス制限のため見送りました。"
                elif timeouts >= PAGE_TIMEOUTS:
                    skip_reason = "接続の失敗が続いたため見送りました。"
            day, clock = stamp().split()
            yield dict(
                url=entry["url"],
                key=identify(entry["url"]),
                user=SOURCES_BY_URL[url].product,
                title=(entry["title"] or entry["url"])[:200],
                text=text[:TEXT_LIMIT],
                fullText=full,
                posted=entry["posted"],
                sources=[label],
                date=day,
                time=clock,
                searchFirst=first,
            )
