"""Rank articles locally, using content available before summarization."""
import re

LEVELS = {
    "入門": ("入門", "初心者", "初級", "はじめての", "初めての", "beginner"),
    "中級": ("中級", "intermediate"),
    "上級": ("上級", "熟練者向け", "advanced"),
}
KINDS = {
    "手順": ("手順", "手引き", "チュートリアル", "ハンズオン", "tutorial", "how to"),
    "比較": ("比較", "比べてみ", "comparison", "versus"),
    "実測": ("実測", "計測した", "測定結果", "ベンチマーク", "benchmark"),
}


def validate_reading(reading):
    if not isinstance(reading, dict) or reading.get("level", "") not in ("", *LEVELS):
        raise ValueError("読む順番の難易度を確認してください。")
    for field in ("first", "last", "kinds"):
        values = reading.get(field, [])
        if (not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values)
                or len(",".join(values)) > 350):
            raise ValueError("読む順番の分野と記事の種類を確認してください。")
    if any(kind not in KINDS for kind in reading.get("kinds", [])):
        raise ValueError("読む順番の記事の種類を確認してください。")


def rank_article(article, reading):
    """Prefer explicit topics first, then matching level and kind. Zero is neutral."""
    tags = article.get("tags")
    labels = tags if isinstance(tags, list) else [tags]
    subject = " ".join(s for s in [article.get("title"), *labels] if isinstance(s, str)).lower()
    body = article.get("text")
    text = subject + " " + body.lower() if isinstance(body, str) else subject
    words = None

    def matches(term):
        nonlocal words
        if re.fullmatch("[a-z0-9]{1,3}", term):
            # For example, AI should not match explain.
            if words is None:
                words = set(re.findall("[a-z0-9]+", text))
            return term in words
        return term in text

    reasons = []
    score = 0
    # A topic outweighs both the level and the kind. An explicit priority wins overlaps.
    for field, value, label in (("first", 3, "優先する分野"), ("last", -3, "優先度が低めの分野")):
        topic = next((term for term in reading.get(field, []) if matches(term)), None)
        if topic:
            score = value
            reasons.append(f"{label}「{topic}」")
            break
    level = reading.get("level")
    if level:
        for source in (subject, text):
            found = [name for name, clues in LEVELS.items() if any(c in source for c in clues)]
            if found:
                if found == [level]:
                    score += 1
                    reasons.append(level)
                break
    kinds = [kind for kind in reading.get("kinds", []) if any(c in text for c in KINDS.get(kind, ()))]
    if kinds:
        score += 1
        reasons.extend(kinds)
    return {"score": score, "reasons": reasons}


def reading_ranks(items, reading):
    return {item["key"]: rank_article(item, reading) for item in items if not item.get("members")}
