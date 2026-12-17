"""Answer questions across saved items, with provenance through each reduction."""
import re
from collections import Counter

from discovery import generate, public_sources


def terms(question):
    words = re.findall(r"[a-z0-9][a-z0-9.+#_-]*|[一-龯ぁ-んァ-ヶー]+", question.lower())
    tokens = set()
    for word in words:
        if word.isascii():
            tokens.add(word)
        else:
            tokens.update(word[i:i+2] for i in range(len(word) - 1)
                          if not re.fullmatch("[ぁ-ん]+", word[i:i+2]))
    return tokens


def material(item, tokens, period):
    title = item["title"]
    summary = item.get("summary", "")
    body = item.get("text", "")
    header = " ".join([title, summary, *item["tags"]]).lower()
    folded = body.lower()
    positions = [folded.find(t) for t in tokens]
    hits = [i for i in positions if i >= 0]
    start = max(0, min(hits, default=0) - 200)
    score = sum(3 for t in tokens if t in header) + len(hits)
    source = dict(name=title, url=item["url"], kind="収集", date=item["date"])
    text = f'{period} {item["date"]} {item["s"]} {title}\n{summary[:900]}\n{body[start:start+700]}'
    return dict(text=text, refs=[source], score=score, keys=[item["key"]])


def records(items, groups, tokens, scan):
    selected = []
    report = []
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
                rows.append(material(item, tokens, period))
            else:
                continue
            for entry in item["history"]:
                for point in entry["points"]:
                    text = f'{period} 調査結果 {entry["question"]}\n{point["text"]}'
                    folded = text.lower()
                    score = sum(2 for t in tokens if t in folded)
                    ref = dict(name=point["name"], url=point["url"], kind="調査")
                    rows.append(dict(text=text, score=score, refs=[ref],
                                     keys=[item["key"], *item.get("members", [])]))
        if not scan:
            rows.sort(key=lambda row: -row["score"])
            rows = [row for row in rows if row["score"]][:10]
        selected.extend(rows)
        counts = "、".join(f"{s} {n}件" for s, n in sites.items())
        report.append(f'{period}　記事・投稿{sum(sites.values())}件' +
                      (f'（{counts}）' if counts else '') + f'／送信資料{len(rows)}件')
    return selected, report


def summarize_group(rows, prompt, check):
    result = generate(
        '質問に日本語で回答してください。今回の資料だけを根拠にし、過去の会話は質問の解釈にだけ使う。'
        '期間の比較では対象期間と直前の期間を区別する。件数は集計に従い、部分資料の傾向を全体に広げない。'
        '根拠のある要点を最大4件。各要点に資料番号（0始まり）とその資料内にある連続した短い引用を付ける。'
        '根拠がない場合は空配列。形式は[{"text":"要点","source":0,"quote":"引用"}]。',
        dict(prompt, 資料=[{"番号": i, "内容": row["text"]} for i, row in enumerate(rows)]),
        before_send=check)
    if not isinstance(result, list):
        raise ValueError("回答形式を確認できません。再試行してください。")
    points = []
    for point in result:
        if not isinstance(point, dict):
            continue
        index, text, quote = (point.get(k) for k in ("source", "text", "quote"))
        if (type(index) is int and 0 <= index < len(rows) and isinstance(text, str) and text.strip()
                and isinstance(quote, str) and len(quote.strip()) >= 6 and quote in rows[index]["text"]):
            points.append(dict(text=text.strip()[:1200], refs=rows[index]["refs"]))
            if len(points) == 4:
                break
    if result and not points:
        raise ValueError("回答の引用を資料と照合できません。再試行してください。")
    return points


def answer(state, request, check):
    question = request["question"].strip()
    if not 1 <= len(question) <= 500:
        raise ValueError("質問を1〜500文字で入力してください。")
    context = request.get("context", "")[:3000]
    tokens = terms(question)
    if context:
        tokens.update(terms(context.splitlines()[0]))
    rows, report = records(state["items"], request["groups"], tokens, request["scan"])
    keys = sorted({key for row in rows for key in row["keys"]})
    if request.get("query"):
        pages = public_sources(request["query"], before_send=check)
        for page in pages:
            ref = dict(name=page["title"], url=page["url"], kind="Web")
            rows.append(dict(text="Web " + page["title"] + "\n" + page["text"][:4000], refs=[ref]))
        report.append(f"Web　公開ページ{len(pages)}件")
    if not rows:
        raise ValueError("関連資料がありません。全件を選ぶか、期間や質問を変えてください。")
    prompt = {"質問": question, "直前の会話": context, "集計": report}
    while True:
        points = []
        for i in range(0, len(rows), 10):
            points.extend(summarize_group(rows[i:i+10], prompt, check))
        if not points:
            raise ValueError("資料から回答の根拠を確認できませんでした。")
        if len(rows) <= 10 or len(points) == 1:
            return dict(points=points, keys=keys, report=report)
        rows = []
        for point in points:
            ref = point["refs"][0]
            label = ref["kind"] + " " + ref.get("date", "")
            rows.append(dict(text=label + "\n" + point["text"], refs=point["refs"]))
