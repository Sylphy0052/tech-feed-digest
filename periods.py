"""Japan time: calendar dates for articles, exclusive end dates for scheduled windows."""
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from reader import posting_time, stamp

DAY = timedelta(days=1)


def previous_collections(state):
    """Preserve recognizable pre-calendar logs without guessing results from article counts."""
    if "collectionHistory" in state:
        return state["collectionHistory"]
    history = []
    for run in state.get("runs", []):
        message = run.get("message", "")
        match = re.match(r"(定期実行|手動・現在の条件|手動・定期条件)　通常取得 追加\d+件(?:・過去記事 追加\d+件)?　"
                         r"(\d{4}-\d\d-\d\d) (\d\d:\d\d)以上〜(\d{4}-\d\d-\d\d) \3未満（日本時間）", message)
        if match:
            kind, start, clock, last = match.groups()
            try:
                first = (date.fromisoformat(start) + DAY).isoformat()
            except (ValueError, OverflowError):
                continue
            outcomes = re.findall(r" / [^/　]+ (取得成功|取得失敗|中断)　", message)
            failed = any(outcome != "取得成功" for outcome in outcomes)
            history.append(dict(first=first, last=last, clock=clock, stamp=run["stamp"], kind=kind,
                                legacy=message, failed=failed, partial=failed and "取得成功" in outcomes))
    return history


def cutoff(settings):
    return (settings.get("daily") or {}).get("time", "08:00")


def posting_day(value, clock=None):
    """Without a schedule clock, use the actual publication date in Japan."""
    posted = posting_time(value or "")
    if not posted.endswith("+09:00"):
        return ""
    day = date.fromisoformat(posted[:10])
    if clock is not None and posted[11:16] >= clock:
        if day == date.max:
            return ""
        day += DAY
    return day.isoformat()


def article_day(item, basis):
    if basis == "acquired":
        return item["date"]
    if basis != "posted":
        raise ValueError("日付の基準を確認してください。")
    return posting_day(item.get("posted"))


@dataclass(frozen=True)
class Period:
    first: str
    last: str
    clock: str | None
    closed: str

    @property
    def historical(self):
        return self.first < self.closed

    @property
    def search_bounds(self):
        if not self.historical:
            return ""
        # The search engine has calendar-day granularity. Filter by the exact time locally.
        after = date.fromordinal(max(1, date.fromisoformat(self.first).toordinal() - 2))
        before = date.fromisoformat(self.last) + DAY
        return f" after:{after} before:{before}"

    def coverage(self, observed):
        """Report only days actually observed. A span can contain holes."""
        found = sorted(date.fromisoformat(d) for d in observed if self.contains(d))
        missing = []
        start = date.fromisoformat(self.first)
        for day in found + [date.fromisoformat(self.last) + DAY]:
            if day > start:
                end = day - DAY
                missing.append(str(start) if start == end else f"{start}〜{end}")
            start = day + DAY
        span = "なし"
        if found:
            span = str(found[0]) if len(found) == 1 else f"{found[0]}〜{found[-1]}のうち{len(found)}日"
        return f"投稿を確認した日 {span}・未確認の日 " + ("、".join(missing) or "なし")

    def contains(self, day):
        return self.first <= day <= self.last

    def excludes_date(self, posted, lookback_hours=0):
        """Rule out a date only if no publication time on it can fall in the window."""
        value = posting_time(posted or "")
        if len(value) != 10:
            return False
        # Compare relative to midnight to avoid overflowing at the limits of the date range.
        midnight = datetime.fromisoformat(value)
        clock = self.clock or "00:00"
        start = datetime.fromisoformat(f"{self.first}T{clock}") - midnight
        end = datetime.fromisoformat(f"{self.last}T{clock}") - midnight
        if self.clock:
            start -= DAY + timedelta(hours=lookback_hours)
        else:
            end += DAY
        # UTC+14 through UTC-12 span [previous day 19:00, following day 21:00) in Japan.
        return end <= -timedelta(hours=5) or start >= DAY + timedelta(hours=21)

    def in_lookback(self, posted, hours):
        """Only timestamps with a known offset can precede a scheduled window by a known duration."""
        if not hours or not self.clock:
            return False
        value = posting_time(posted or "")
        if not value.endswith("+09:00"):
            return False
        start = datetime.fromisoformat(f"{self.first}T{self.clock}+09:00") - DAY
        return start - timedelta(hours=hours) <= datetime.fromisoformat(value) < start

    @property
    def label(self):
        if self.clock is None:
            end = date.fromisoformat(self.last) + DAY
            return f"{self.first} 00:00以上〜{end} 00:00未満（日本時間）"
        start = date.fromisoformat(self.first) - DAY
        return f"{start} {self.clock}以上〜{self.last} {self.clock}未満（日本時間）"


def collection_period(settings, *, daily=None, hourly=False, selection=None):
    clock = cutoff(settings)
    if daily:
        return Period(daily, daily, clock, closed=daily)
    # Older tabs submitted end dates without a basis. Respect their confirmed range.
    if selection is not None and "basis" in selection:
        if selection["basis"] != "posted":
            raise ValueError("投稿日の指定を確認してください。")
        clock = None
    current = posting_day(stamp() + "+09:00", clock)
    closed = (date.fromisoformat(current) - DAY).isoformat()
    if hourly:
        return Period(current, current, clock, closed=closed)
    if selection is None:
        return Period(closed, closed, clock, closed=closed)
    first, last = selection["first"], selection["last"]
    if (date.fromisoformat(first).isoformat() != first or date.fromisoformat(last).isoformat() != last
            or not "0001-01-02" <= first <= last <= current):
        raise ValueError("進行中の期間までの開始日と終了日を指定してください。")
    return Period(first, last, clock, closed=closed)
