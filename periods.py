"""Posting windows are named for their exclusive end in Japan time."""
from dataclasses import dataclass
from datetime import date, timedelta

from reader import posting_time, stamp

DAY = timedelta(days=1)


def cutoff(settings):
    return (settings.get("daily") or {}).get("time", "08:00")


def posting_day(value, clock):
    posted = posting_time(value or "")
    if not posted.endswith("+09:00"):
        return ""
    day = date.fromisoformat(posted[:10])
    if posted[11:16] >= clock:
        if day == date.max:
            return ""
        day += DAY
    return day.isoformat()


def article_day(item, basis, clock):
    if basis == "acquired":
        return item["date"]
    if basis != "posted":
        raise ValueError("日付の基準を確認してください。")
    return posting_day(item.get("posted"), clock)


@dataclass(frozen=True)
class Period:
    first: str
    last: str
    clock: str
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

    @property
    def start(self):
        return (date.fromisoformat(self.first) - DAY).isoformat()

    @property
    def label(self):
        return f"{self.start} {self.clock}以上〜{self.last} {self.clock}未満（日本時間）"


def collection_period(settings, *, daily=None, hourly=False, selection=None):
    clock = cutoff(settings)
    if daily:
        return Period(daily, daily, clock, closed=daily)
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
