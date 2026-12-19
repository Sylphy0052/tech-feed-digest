"""Compare two ways of finding articles for six days without touching the app (Issue #123).

A collects new GitHub repositories and two RSS feeds. B follows terms taken from useful articles.
The reader rates a mixed list without being told which method found each article.
"""

import argparse
import fcntl
import json
import os
import random
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from collections.abc import Iterable, Iterator
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from itertools import zip_longest
from pathlib import Path
from urllib.parse import urlsplit

from collect import known_keys, seen_before
from discovery import UsageLimitError, generate, search, summarize
from feeds import feed_elements
from reader import JST, preview

APP_DATABASE = Path.home() / ".local/share/tech-feed-digest/feed.sqlite"
APP_ADDRESS = ("127.0.0.1", 8765)
STATE_DIR = Path.home() / ".local/share/tech-feed-digest-trial"
SHEET_DIR = Path(__file__).resolve().parent / "data/trial"

# Claude calls before this moment would distort the measurements of Issue #114.
OPENS_AT = datetime(2026, 12, 22, 0, 5, tzinfo=JST)
FIRST_DAY = date(2026, 12, 22)
TRIAL_DAYS = 6
EXTRA_DAYS = 2
SLOTS_PER_METHOD = 3
SEED_SEARCHES = 3
FETCH_LIMIT = 12
BATCH_SIZE = 6
EXCERPT_LENGTH = 6000
MIN_SCORE = 4
RECENT_DAYS = 30
FEED_BYTES = 5_000_000
WAIT_MINUTES = 30
METHODS = {"A": "新着", "B": "関連"}
RATINGS = {"1": "初めて知って役立った", "2": "関連はある", "3": "不要"}
USEFUL = "1"

SEEDS = (
    {
        "url": "https://github.com/RitOnchain/awesome-free-ai-apis",
        "title": "無料で使えるAI APIの一覧",
        "langs": ["en", "zh"],
    },
    # The post itself is never sent to the model, so its terms are chosen by hand.
    {
        "url": "https://x.com/0xMovez/status/2125577359269019791",
        "title": "AIエージェントのチームを作る講座",
        "langs": ["en", "ko"],
        "terms": [
            "Gemini 4 Neon agent team",
            "multi-agent orchestration",
            "subagent role design",
        ],
    },
    {
        "url": "https://scottspence.com/posts/measuring-claude-code-skill-activation-with-sandboxed-evals",
        "title": "Skillsの発動率を設定別に測った記事",
        "langs": ["en", "zh"],
    },
    {
        "url": "https://hey-grace.dev/posts/harness-for-ai-agents",
        "title": "個人開発者によるハーネスの実践記事",
        "langs": ["en", "ko"],
    },
    {
        "url": "https://github.com/itsthecsguy/ratchet",
        "title": "指示書を機械的な検査へ変えるツール",
        "langs": ["en", "zh"],
    },
)
EVIDENCE_WORDS = {
    "en": "tried measured results",
    "zh": "实测 效果",
    "ko": "적용 후기 실측",
}
# These queries ignore ratings so that the results do not narrow to known topics.
EXPLORATION = (
    ("coding agent claims done while tests fail how we fixed it", "en"),
    ("AI 编程 代理 长任务 丢失上下文 解决 实践", "zh"),
    ("AI 코딩 에이전트 코드 리뷰 품질 개선 경험", "ko"),
    ("legacy codebase AI coding agent lessons learned failure", "en"),
    ("AI 编程 团队 规范 落地 踩坑", "zh"),
    ("AI 코딩 에이전트 비용 절감 실험 결과", "ko"),
    ("AI generated code regression prevention experiment", "en"),
    ("AI 编程 代理 测试 生成 质量 评估", "zh"),
)
GITHUB_QUERIES = (
    "harness claude code",
    "context engineering agent",
    "agent evals",
    "claude code hooks",
    "free llm api",
)
# hamel.dev rejects the default Python client name.
FEED_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; feed-reader)"}
FEEDS = ("https://hamel.dev/index.xml", "https://martinfowler.com/feed.atom")


class NotOpenYet(RuntimeError):
    """Claude must not be called before the observation period of Issue #114 ends."""


def now() -> datetime:
    return datetime.now(JST)


def normalize(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.")
    path = parts.path.rstrip("/")
    if host == "github.com":
        # Files and tabs inside a repository count as the repository itself.
        path = "/".join(path.split("/")[:3]).lower()
    query = "&".join(
        p
        for p in parts.query.split("&")
        if p and not p.startswith(("utm_", "ref=", "fbclid="))
    )
    return host + path + ("?" + query if query else "")


def one_line(text: str, limit: int = 200) -> str:
    return re.sub(r"[\[\]<>`]", " ", " ".join(text.split()))[:limit].strip()


def load_state() -> dict:
    path = STATE_DIR / "state.json"
    if path.exists():
        return json.loads(path.read_text())
    return {
        "seeds": [dict(s, initial=True) for s in SEEDS],
        "used": [],
        "pool": {},
        "seen": [],
        "days": [],
    }


def save_state(state: dict) -> None:
    path = STATE_DIR / "state.json"
    draft = path.with_suffix(".tmp")
    draft.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    os.replace(draft, path)


def read_app() -> dict:
    with sqlite3.connect(f"file:{APP_DATABASE}?mode=ro", uri=True) as db:
        row = db.execute("SELECT body FROM feed WHERE id=1").fetchone()
    return json.loads(row[0]) if row else {"items": [], "removed": []}


def is_app_running() -> bool:
    with socket.socket() as probe:
        probe.settimeout(2)
        return probe.connect_ex(APP_ADDRESS) == 0


def wait_for_daily(today: date) -> bool:
    """Return False when the app's own daily collection does not finish in time."""
    started = now()
    scheduled = started.replace(hour=9, minute=WAIT_MINUTES, second=0, microsecond=0)
    deadline = max(scheduled, started + timedelta(minutes=WAIT_MINUTES))
    while is_app_running():
        app = read_app()
        if not app.get("settings", {}).get("daily") or app.get("lastDaily") == today.isoformat():
            return True
        if now() >= deadline:
            return False
        time.sleep(60)
    return True


class Claude:
    """Count each call and refuse to start one before the trial opens."""

    def __init__(self) -> None:
        self.calls = 0

    def check(self) -> None:
        if now() < OPENS_AT:
            raise NotOpenYet(f"{OPENS_AT:%Y-%m-%d %H:%M}より前はClaudeを呼びません。")
        self.calls += 1


def read_article(url: str) -> dict:
    page = preview(url)
    text = page["text"]
    if urlsplit(page["url"]).hostname == "github.com":
        # Leave out the navigation that GitHub puts before the README.
        text = text.partition("Repository files navigation")[2] or text
    if not text.strip():
        raise ValueError("本文が空です。")
    return {
        "title": one_line(page["title"].removeprefix("GitHub - ").removesuffix(" · GitHub")),
        "text": text.strip(),
        "posted": page["posted"],
    }


def github_candidates(today: date, stats: Counter) -> Iterator[list[dict]]:
    since = today - timedelta(days=RECENT_DAYS)
    for words in GITHUB_QUERIES:
        # Stars only drop empty repositories here. They are never part of the score.
        query = f"{words} created:>={since} stars:>=10 fork:false archived:false"
        job = subprocess.run(
            [
                "gh",
                "api",
                "-X",
                "GET",
                "search/repositories",
                "-f",
                f"q={query}",
                "-f",
                "per_page=30",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if job.returncode:
            stats["A 検索失敗"] += 1
            continue
        yield [
            {"url": r["html_url"], "title": r["full_name"]}
            for r in json.loads(job.stdout)["items"]
        ]


def feed_date(entry) -> date | None:
    raw = (
        entry.findtext("{*}published")
        or entry.findtext("{*}updated")
        or entry.findtext("{*}pubDate")
        or ""
    )
    try:
        return datetime.fromisoformat(raw.strip()).date()
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(raw).date()
    except (ValueError, TypeError):
        return None


def feed_candidates(today: date, stats: Counter) -> Iterator[list[dict]]:
    since = today - timedelta(days=RECENT_DAYS)
    for url in FEEDS:
        try:
            request = urllib.request.Request(url, headers=FEED_HEADERS)
            with urllib.request.urlopen(request, timeout=30) as response:
                xml = response.read(FEED_BYTES + 1)
            if len(xml) > FEED_BYTES:
                raise ValueError("RSSが大きすぎます。")
            entries = feed_elements(xml.decode("utf-8"))
        except (OSError, ValueError):
            stats["A RSS失敗"] += 1
            continue
        found = []
        for entry in entries:
            links = entry.findall("{*}link")
            link = next(
                (e for e in links if e.get("rel", "alternate") == "alternate"), None
            )
            target = (
                (link.get("href") or link.text or "").strip()
                if link is not None
                else ""
            )
            posted = feed_date(entry)
            if target.startswith("https://") and posted and posted >= since:
                found.append(
                    {"url": target, "title": one_line(entry.findtext("{*}title") or "")}
                )
        yield found


def add_terms(state: dict, claude: Claude, stats: Counter) -> None:
    for seed in state["seeds"]:
        if seed.get("terms"):
            continue
        try:
            text = read_article(seed["url"])["text"]
            result = generate(
                "関連する実践記事を別の言語で検索するための固有語を3個選ぶ。"
                "手法名、設定名、ツールの機能名、失敗の症状など、この資料に特徴的で、他の人の記事にも出てくる語にする。"
                "資料の著者名とサイト名は除く。各語は英語で60文字以内。"
                '{"terms":["語1","語2","語3"]}',
                text[:EXCERPT_LENGTH],
                before_send=claude.check,
            )
        except UsageLimitError:
            raise
        except ValueError:
            stats["B 固有語の抽出失敗"] += 1
            continue
        terms = result.get("terms") if isinstance(result, dict) else None
        valid = (
            [one_line(t, 60) for t in terms if isinstance(t, str) and t.strip()]
            if isinstance(terms, list)
            else []
        )
        if valid:
            seed["terms"] = valid[:3]
        else:
            stats["B 固有語の抽出失敗"] += 1


def seed_queries(state: dict) -> Iterator[tuple[str, str]]:
    """Yield unused term and language pairs, taking seeds in turn and newly rated ones first."""
    used = {tuple(pair) for pair in state["used"]}
    groups = (
        [s for s in state["seeds"] if not s.get("initial")],
        [s for s in state["seeds"] if s.get("initial")],
    )
    for group in groups:
        for step in range(6):
            for index, seed in enumerate(group):
                terms = seed.get("terms") or []
                if step % 3 >= len(terms):
                    continue
                pair = (
                    terms[step % 3],
                    seed["langs"][(step % 3 + step // 3 + index) % 2],
                )
                if (pair[0].lower(), pair[1]) not in used:
                    used.add((pair[0].lower(), pair[1]))
                    yield pair


def related_candidates(
    state: dict, claude: Claude, stats: Counter
) -> Iterator[list[dict]]:
    add_terms(state, claude, stats)
    queries = [
        (f"{term} {EVIDENCE_WORDS[lang]}", (term.lower(), lang))
        for term, lang in seed_queries(state)
    ]
    words, lang = EXPLORATION[len(state["days"]) % len(EXPLORATION)]
    for query, pair in [*queries[:SEED_SEARCHES], (words, None)]:
        stats["B 検索"] += 1
        try:
            hits = search(query, before_send=claude.check)
        except UsageLimitError:
            raise
        except ValueError:
            stats["B 検索失敗"] += 1
            continue
        if pair:
            state["used"].append(list(pair))
        yield [{"url": h["url"], "title": one_line(h["title"])} for h in hits]


def pick_new(
    groups: Iterable[list[dict]], method: str, state: dict, known: set, stats: Counter
) -> list[dict]:
    """Take candidates from each source in turn, leaving out what the reader already has."""
    seen = set(state["seen"]) | {normalize(s["url"]) for s in state["seeds"]}
    picked: dict[str, dict] = {}
    for hit in (h for row in zip_longest(*groups) for h in row if h):
        key = normalize(hit["url"])
        stats[f"{method} 候補"] += 1
        if key in state["pool"]:
            methods = state["pool"][key]["methods"]
            if method not in methods:
                methods.append(method)
        elif key in seen or key in picked or seen_before(hit["url"], known):
            stats[f"{method} 除外"] += 1
        elif len(picked) < FETCH_LIMIT:
            picked[key] = dict(hit, key=key, methods=[method])
    return list(picked.values())


def fetch_bodies(candidates: list[dict], stats: Counter, state: dict) -> list[dict]:
    ready = []
    for item in candidates:
        try:
            ready.append({**item, **read_article(item["url"])})
        except ValueError:
            for method in item["methods"]:
                stats[f"{method} 本文取得失敗"] += 1
            state["seen"].append(item["key"])
    return ready


SCORING = (
    "読者は、AIコーディングエージェントの出力の精度を上げる仕組みと、AIの活用事例を探している。"
    "各資料を0〜10点で採点する。内訳は、読者の課題への関係0〜3、持ち帰れる手順・設定例・一覧0〜3、"
    "失敗例や制約の記載0〜2、測定結果や利用条件の具体性0〜2。宣伝が主体なら合計を3点以下にする。"
    "公開日、掲載サイト、星の数は点に影響させない。"
    "knownにある題名、または先に並ぶ資料と同じ内容の転載・翻訳・紹介だけの資料はduplicateをtrueにする。"
    '{"results":[{"id":0,"score":0,"duplicate":false}]}'
)


def score_all(
    candidates: list[dict], state: dict, claude: Claude, stats: Counter
) -> None:
    order = random.sample(candidates, len(candidates))
    shown = [item["title"] for day in state["days"] for item in day.get("items", [])]
    for start in range(0, len(order), BATCH_SIZE):
        batch = order[start : start + BATCH_SIZE]
        known = (
            [s["title"] for s in state["seeds"]]
            + shown
            + [p["title"] for p in state["pool"].values()]
        )
        documents = [
            {"id": i, "title": c["title"], "text": c["text"][:EXCERPT_LENGTH]}
            for i, c in enumerate(batch)
        ]
        try:
            result = generate(
                SCORING,
                {"known": known, "documents": documents},
                before_send=claude.check,
            )
        except UsageLimitError:
            raise
        except ValueError:
            stats["採点失敗"] += len(batch)
            continue
        rows = result.get("results") if isinstance(result, dict) else None
        scores = (
            {
                r["id"]: r
                for r in rows
                if isinstance(r, dict) and type(r.get("id")) is int
            }
            if isinstance(rows, list)
            else {}
        )
        for index, item in enumerate(batch):
            row = scores.get(index)
            if (
                not row
                or type(row.get("score")) not in (int, float)
                or not 0 <= row["score"] <= 10
            ):
                stats["採点失敗"] += 1
                continue
            state["seen"].append(item["key"])
            if row.get("duplicate") is True:
                stats["転載の除外"] += 1
            elif row["score"] >= MIN_SCORE:
                state["pool"][item["key"]] = dict(item, score=row["score"])


def choose(state: dict) -> list[dict]:
    chosen: dict[str, dict] = {}
    for method in METHODS:
        ranked = sorted(
            (p for p in state["pool"].values() if method in p["methods"]),
            key=lambda p: -p["score"],
        )
        for item in ranked[:SLOTS_PER_METHOD]:
            entry = chosen.setdefault(item["key"], dict(item, slots=[]))
            entry["slots"].append(method)
    return random.sample(list(chosen.values()), len(chosen))


def write_sheet(today: date, items: list[dict]) -> Path:
    lines = [
        f"# {today} の記事",
        "",
        "各記事の「評価:」の後に、1〜3の数字を書いて保存する。",
        "",
        *(f"- {number}: {label}" for number, label in RATINGS.items()),
        "",
    ]
    for number, item in enumerate(items, 1):
        quoted = [
            f"> {one_line(line, 800)}"
            for line in item["summary"].splitlines()
            if line.strip()
        ]
        lines += [
            f"## {number}. {item['title']}",
            "",
            f"<{item['url']}>",
            "",
            f"公開日: {item['posted'] or '不明'}",
            "",
        ]
        lines += [*quoted, "", f"ID: {item['id']}", "", "評価: ", ""]
    SHEET_DIR.mkdir(parents=True, exist_ok=True)
    path = SHEET_DIR / f"{today}.md"
    path.write_text("\n".join(lines))
    return path


def read_ratings(day: dict) -> dict[str, str]:
    path = SHEET_DIR / f"{day['date']}.md"
    if not path.exists():
        return {}
    pairs = re.findall(
        r"^ID: ([0-9a-f]{8})\s*^評価:[ \u3000]*([1-3１-３])[ \u3000]*$",
        path.read_text(),
        re.MULTILINE,
    )
    ids = {item["id"] for item in day["items"]}
    return {key: str(int(value)) for key, value in pairs if key in ids}


def is_rated(day: dict) -> bool:
    return "missed" not in day and len(read_ratings(day)) == len(day["items"])


def learn_from_ratings(state: dict, today: date) -> None:
    urls = {s["url"] for s in state["seeds"]}
    for day in state["days"]:
        ratings = read_ratings(day) if "missed" not in day else {}
        for item in day.get("items", []):
            if ratings.get(item["id"]) == USEFUL and item["url"] not in urls:
                langs = ["en", "ko" if len(state["seeds"]) % 2 else "zh"]
                seed = {
                    "url": item["url"],
                    "title": item["title"],
                    "langs": langs,
                    "added": today.isoformat(),
                }
                state["seeds"].append(seed)
                urls.add(item["url"])


def collect_day(state: dict, today: date) -> dict:
    stats: Counter = Counter()
    claude = Claude()
    started = now()
    known = known_keys(read_app())
    learn_from_ratings(state, today)
    fresh = [*github_candidates(today, stats), *feed_candidates(today, stats)]
    related = list(related_candidates(state, claude, stats))
    merged: dict[str, dict] = {}
    for item in pick_new(fresh, "A", state, known, stats) + pick_new(
        related, "B", state, known, stats
    ):
        if item["key"] in merged:
            merged[item["key"]]["methods"] += item["methods"]
        else:
            merged[item["key"]] = item
    score_all(fetch_bodies(list(merged.values()), stats, state), state, claude, stats)
    items = []
    for item in choose(state):
        try:
            summary = summarize(item["text"], before_send=claude.check)["summary"]
        except UsageLimitError:
            raise
        except ValueError:
            stats["要約失敗"] += 1
            summary = "要約できませんでした。リンク先を確認してください。"
        items.append(
            {
                **{k: item[k] for k in ("url", "title", "posted", "score", "slots")},
                "summary": summary,
            }
        )
        items[-1].update(id=secrets.token_hex(4), key=item["key"])
    if not items:
        raise ValueError("提示できる記事が1件もありません。")
    write_sheet(today, items)
    for item in items:
        del state["pool"][item["key"]]
    empty = {m: SLOTS_PER_METHOD - sum(m in i["slots"] for i in items) for m in METHODS}
    stats["Claude呼び出し"] = claude.calls
    return {
        "date": today.isoformat(),
        "started": started.isoformat(),
        "finished": now().isoformat(),
        "items": items,
        "empty": empty,
        "stats": dict(stats),
    }


def collect_today() -> int:
    today = now().date()
    if now() < OPENS_AT:
        print(f"{OPENS_AT:%Y-%m-%d %H:%M}までは実行しません。")
        return 1
    if today > FIRST_DAY + timedelta(days=TRIAL_DAYS + EXTRA_DAYS - 1):
        print("試行期間は終わっています。")
        return 0
    state = load_state()
    if any(d["date"] == today.isoformat() and "missed" not in d for d in state["days"]):
        print("今日の記事は作成済みです。")
        return 0
    if sum(is_rated(d) for d in state["days"]) >= TRIAL_DAYS:
        print("6日分の評価がそろっています。reportで集計できます。")
        return 0
    state["days"] = [d for d in state["days"] if d["date"] != today.isoformat()]
    try:
        if not wait_for_daily(today):
            raise ValueError("アプリの日次取得が時間内に終わりませんでした。")
        day = collect_day(state, today)
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        day = {
            "date": today.isoformat(),
            "missed": f"{type(error).__name__}: {error}",
            "finished": now().isoformat(),
        }
    state["days"].append(day)
    save_state(state)
    if "missed" in day:
        print(f"今日は作成できませんでした。{day['missed']}", file=sys.stderr)
        return 1
    print(f"{SHEET_DIR / (day['date'] + '.md')} に{len(day['items'])}件を書きました。")
    return 0


def judge(fresh: int, related: int) -> str:
    if max(fresh, related) >= 6 and abs(fresh - related) >= 3:
        winner = "A" if fresh > related else "B"
        return f"{METHODS[winner]}の方式を実装の候補にする"
    if max(fresh, related) <= 3:
        return "どちらも実装せず、起点と採点条件を見直す"
    return "保留。どちらも実装しない"


def report() -> int:
    state = load_state()
    for day in state["days"]:
        if "missed" in day:
            print(f"{day['date']} 作成できず: {day['missed']}")
        else:
            print(f"{day['date']} 評価 {len(read_ratings(day))}/{len(day['items'])}件")
    rated = [d for d in state["days"] if is_rated(d)][:TRIAL_DAYS]
    if len(rated) < TRIAL_DAYS:
        # Showing which method is ahead would unblind the remaining ratings.
        print(
            f"評価がそろった日は{len(rated)}日です。{TRIAL_DAYS}日そろうまで、方式別の結果は出しません。"
        )
        return 1
    totals = {m: Counter() for m in METHODS}
    for day in rated:
        ratings = read_ratings(day)
        print(f"\n{day['date']} {json.dumps(day['stats'], ensure_ascii=False)}")
        for method in METHODS:
            totals[method]["空き"] += day["empty"][method]
        for item in day["items"]:
            label = RATINGS[ratings[item["id"]]]
            for method in item["slots"]:
                totals[method][label] += 1
            print(
                f"- {'・'.join(METHODS[m] for m in item['slots'])} / {label} / {item['title']} {item['url']}"
            )
    print()
    for method, counts in totals.items():
        print(
            f"{METHODS[method]}: "
            + "、".join(f"{k} {counts[k]}件" for k in (*RATINGS.values(), "空き"))
        )
    print("判断: " + judge(*(totals[m][RATINGS[USEFUL]] for m in METHODS)))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="2つの集め方を6日間比べる")
    parser.add_argument("command", choices=("collect", "report"))
    command = parser.parse_args().command
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(STATE_DIR / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("別の処理が実行中です。", file=sys.stderr)
            return 1
        return collect_today() if command == "collect" else report()


if __name__ == "__main__":
    sys.exit(main())
