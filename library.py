"""Answer questions across saved items, with provenance through each reduction."""
import re
from collections import Counter
from contextlib import nullcontext

from discovery import WebResearch, generate, public_sources
from periods import article_day, cutoff

EXCERPT_LIMIT = 700


def japanese_terms(text, size):
    return {word[i:i+size]
            for word in re.findall(r"[一-龯ぁ-んァ-ヶー]+", text)
            for i in range(len(word) - size + 1)
            if not re.fullmatch("[ぁ-ん]+", word[i:i+size])}


def terms(question):
    words = re.findall(r"[a-z0-9][a-z0-9.+#_-]*", question.lower())
    return set(words) | japanese_terms(question, 2)


def excerpt(body, hits):
    if len(body) <= EXCERPT_LIMIT or not hits:
        return body[:EXCERPT_LIMIT]
    last = len(body) - EXCERPT_LIMIT
    # Keep the first match and its context on ties. Include the end even when
    # the final window doesn't line up with the 100-character stride.
    first = min(last, max(0, min(hits.values()) - 200))
    best, coverage = first, 0
    # Two terms can fit together only between strides. Also try their offsets.
    offsets = sorted({pos for pos in hits.values() if 0 < pos < last and pos % 100})
    for start in (first, *range(0, last, 100), last, *offsets):
        window = body[start:start + EXCERPT_LIMIT].lower()
        count = sum(token in window for token in hits)
        if count > coverage:
            best, coverage = start, count
            if coverage == len(hits):
                break
    return body[best:best + EXCERPT_LIMIT]


def phrase_bonus(text, phrases):
    return sum(3 for phrase in phrases if phrase in text)


def material(item, tokens, period, day, phrases=()):
    title = item["title"]
    summary = item.get("summary", "")
    body = item.get("text", "")
    header = " ".join([title, summary, *item["tags"]]).lower()
    folded = body.lower()
    hits = {t: pos for t in tokens if (pos := folded.find(t)) >= 0}
    score = sum(3 for t in tokens if t in header) + len(hits)
    score += phrase_bonus(header, phrases) + phrase_bonus(folded, phrases)
    source = dict(name=title, url=item["url"], kind="収集", date=day, period=period)
    return dict(text=summary[:900], body=body, hits=hits,
                info=f'{item["s"]} {day} {title}', ref=source,
                score=score, keys=[item["key"]])


def records(items, groups, tokens, scan, *, basis="posted", clock="08:00",
            hybrid_query=None, check=None, cache=None):
    selected = []
    report = []
    # Reward contiguous matches without changing keyword-only results or excerpt selection.
    phrases = japanese_terms(hybrid_query, 4) if hybrid_query else ()
    if hybrid_query:
        from hybrid import SearchCache, rank
        if cache is None:
            cache = SearchCache()
    for group in groups:
        keys = set(group["keys"])
        period = group["label"]
        rows = []
        sites = Counter()
        for item in items:
            if item.get("members"):
                if not keys.issuperset(item["members"]):
                    continue
            elif item["key"] in keys:
                sites[item["s"]] += 1
                day = article_day(item, basis, clock) or "投稿時刻不明"
                rows.append(material(item, tokens, period, day, phrases))
            else:
                continue
            for entry in item["history"]:
                for point in entry["points"]:
                    folded = (entry["question"] + "\n" + point["text"]).lower()
                    score = sum(2 for t in tokens if t in folded)
                    score += phrase_bonus(folded, phrases)
                    ref = dict(name=point["name"], url=point["url"], kind="調査", period=period)
                    rows.append(dict(text=point["text"], info=entry["question"], score=score, ref=ref,
                                     keys=[item["key"], *item.get("members", [])]))
        if hybrid_query:
            rows = rank(rows, hybrid_query, check, cache)
        elif not scan:
            rows.sort(key=lambda row: -row["score"])
            rows = [row for row in rows if row["score"]][:10]
        for row in rows:
            if "body" in row:
                row["text"] += "\n" + excerpt(row.pop("body"), row.pop("hits"))
        selected.extend(rows)
        counts = "、".join(f"{s} {n}件" for s, n in sites.items())
        report.append(f'{period}　記事・投稿{sum(sites.values())}件' +
                      (f'（{counts}）' if counts else '') + f'／送信資料{len(rows)}件')
    return selected, report


def summarize_group(rows, prompt, check, research):
    result = generate(
        '質問に日本語で回答してください。今回の資料だけを根拠にし、過去の会話は質問の解釈にだけ使う。'
        '期間の比較では対象期間と直前の期間を区別する。件数は集計に従い、部分資料の傾向を全体に広げない。'
        '根拠のある要点を最大4件。各要点に資料番号（0始まり）と「内容」にある連続した6文字以上の'
        '短い引用を付ける。「補足」のタイトルや過去の質問は根拠に使わない。'
        '根拠がない場合は空配列。形式は[{"text":"要点","source":0,"quote":"引用"}]。',
        dict(prompt, 資料=[{"番号": i, "期間": row["ref"]["period"], "種別": row["ref"]["kind"],
                          "補足": row.get("info", ""), "内容": row["text"]} for i, row in enumerate(rows)]),
        before_send=check, research=research)
    if not isinstance(result, list):
        raise ValueError("回答形式を確認できません。再試行してください。")
    points = []
    for point in result:
        if not isinstance(point, dict):
            continue
        index, text, quote = (point.get(k) for k in ("source", "text", "quote"))
        if (type(index) is int and 0 <= index < len(rows) and isinstance(text, str) and text.strip()
                and isinstance(quote, str) and len(quote.strip()) >= 6 and quote in rows[index]["text"]):
            points.append(dict(text=text.strip()[:1200], ref=rows[index]["ref"]))
            if len(points) == 4:
                break
    if result and not points:
        raise ValueError("回答の引用を資料と照合できません。再試行してください。")
    return points


def answer(state, request, check, *, cache_path=None):
    question = request["question"].strip()
    if not 1 <= len(question) <= 500:
        raise ValueError("質問を1〜500文字で入力してください。")
    context = request.get("context", "")[:3000]
    tokens = terms(question)
    if context:
        tokens.update(terms(context.splitlines()[0]))
    hybrid_query = None
    if request.get("hybrid") and not request["scan"]:
        hybrid_query = question + ("\n" + context.splitlines()[0] if context else "")
    storage = nullcontext()
    if hybrid_query and cache_path is not None:
        from hybrid import persistent_cache
        storage = persistent_cache(cache_path, request["version"])
    with storage as cache:
        rows, report = records(state["items"], request["groups"], tokens, request["scan"],
                               basis=request.get("basis", "acquired"), clock=cutoff(state.get("settings", {})),
                               hybrid_query=hybrid_query, check=check, cache=cache)
    keys = sorted({key for row in rows for key in row["keys"]})
    notice = ""
    research = WebResearch() if request.get("query") else None
    if research:
        try:
            pages, notice = public_sources(request["query"], research, before_send=check)
        except ValueError as exc:
            if research.notice:
                raise ValueError(f"{exc} {research.notice}") from exc
            raise
        for page in pages:
            ref = dict(name=page["title"], url=page["url"], kind="Web", period="期間外も含む")
            rows.append(dict(text=page["text"][:4000], info=page["title"], ref=ref))
        report.append(f"Web　公開ページ{len(pages)}件")
    if not rows:
        raise ValueError("関連資料がありません。全件を選ぶか、期間や質問を変えてください。" + notice)
    try:
        points = answer_points(rows, question, context, report, check, research)
    except ValueError as exc:
        if notice:
            raise ValueError(f"{exc} {notice}") from exc
        raise
    if research:
        research.remaining()
    if notice:
        report.append(notice)
    return dict(points=points, keys=keys, report=report)


def answer_points(rows, question, context, report, check, research):
    prompt = {"質問": question, "直前の会話": context, "集計": report}
    while True:
        points = []
        for i in range(0, len(rows), 10):
            points.extend(summarize_group(rows[i:i+10], prompt, check, research))
        if not points:
            raise ValueError("資料から回答の根拠を確認できませんでした。")
        if len(rows) <= 10 or len(points) == 1:
            return points
        rows = points
