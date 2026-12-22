"""Direct feed collection with scripted HTTP responses and no external calls."""
import http.client
import io
import json
import socket
import ssl
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app
import collect
import reader


FULL_TEXT = "This is the full text of the published article."


def response(content="", status=200, mime="text/html", location=""):
    reply = Mock(status=status, length=None)
    reply.headers.get_content_type.return_value = mime
    reply.getheader.side_effect = lambda name, default=None: location if name == "Location" else default
    reply.read1.side_effect = [content.encode(), b""]
    return reply


def feed(names, prefix="https://qiita.com/example/items/"):
    entries = "".join(f"<entry><published>2026-01-01T09:00+09:00</published>"
                      f"<link href='{prefix}{name}'/><summary>excerpt {name}</summary></entry>"
                      for name in names)
    return response(f"<feed>{entries}</feed>", mime="application/atom+xml")


def article(marker="mdContent-inner"):
    return response(f'<div class="{marker}">{FULL_TEXT}</div>')


def run_reader(args, *, input, **kwargs):
    # Keep both sides of the subprocess JSON protocol and the actual reader checks.
    result = reader.read_request(io.StringIO(input), feed="--feed" in args)
    return subprocess.CompletedProcess(args, 0, stdout=json.dumps(result))


class FeedRetry(unittest.TestCase):
    def fetch(self, *replies, site="Qiita", current=lambda: True, deleted=None, waiting=None, settings=None):
        kind = "qiitaTags" if site == "Qiita" else "zennTopics"
        if settings is None:
            settings = dict(sites=[site], terms=[], exclude=[], feeds=[dict(kind=kind, name="python", limit=5)])
        self.events = []
        self.sent = []

        def wait(seconds):
            self.events.append(seconds)
            if waiting:
                waiting()

        def summarize(text, **kwargs):
            self.sent.append(text)
            return dict(summary="summary " + text, tags=[])

        with (patch("periods.stamp", return_value="2026-01-02 08:10"),
              patch("reader.subprocess.run", side_effect=run_reader),
              patch("reader.address"), patch("reader.socket.create_connection"),
              patch("reader.ssl.create_default_context"), patch("reader.http.client.HTTPConnection") as conn,
              patch("feeds.sleep", side_effect=wait), patch("collect.summarize", side_effect=summarize)):
            conn.return_value.request.side_effect = lambda method, path, **kw: self.events.append(path)
            conn.return_value.getresponse.side_effect = replies
            return collect.collect(settings, dict(items=[], removed=[]), current, deleted)

    def test_qiita_api_drafts_need_matching_article_publication(self):
        settings = dict(sites=["Qiita"], terms=[], exclude=[], expanded=True,
                        feeds=[dict(kind="qiitaTags", name="python", limit=5)])
        rows, replies = [], []
        for name, uuid, published in [("correct", "correct", "2026-01-01T00:00:00Z"),
                                      ("wrong", "other", "2026-01-01T00:00:00Z"),
                                      ("missing", "missing", None)]:
            rows.append(dict(url="https://qiita.com/example/items/" + name, title=name, body="api",
                             created_at="2025-10-31T00:00:00Z", updated_at="2026-01-01T05:00:00Z"))
            store = dict(article=dict(article=dict(uuid=uuid, publishedAt=published)))
            replies.append(response(
                '<script type="application/ld+json">{"datePublished":"2025-10-31T00:00:00Z"}</script>'
                '<script type="application/json" data-js-react-on-rails-store="AppStoreWithReactOnRails">'
                + json.dumps(store) + '</script><div class="mdContent-inner">' + FULL_TEXT + '</div>'))
        result = self.fetch(feed([]), response(json.dumps(rows), mime="application/json"), *replies,
                            settings=settings)
        self.assertEqual([(i["title"], i["posted"]) for i in result["items"]],
                         [("correct", "2026-01-01T09:00:00+09:00")])
        self.assertCountEqual([e["title"] for e in result["undated"].values()], ["wrong", "missing"])
        self.assertEqual(self.sent, [FULL_TEXT])

    def official(self, site, links, *replies, enabled=True, terms=None, exclude=None):
        def search(prompt, *, search_term, search_domains, **kwargs):
            call = dict(type="tool_use", id="first", name="WebSearch", input=dict(query=search_term, allowed_domains=search_domains))
            hits = [dict(url=link, title="result") for link in links]
            result = dict(type="tool_result", tool_use_id="first", content="Links: " + json.dumps(hits))
            return [dict(type="assistant", message=dict(content=[call])),
                    dict(type="user", message=dict(content=[result]))]

        settings = dict(sites=[site], terms=terms or ["codex"], exclude=exclude or [], officialRss=enabled)
        with patch("discovery.ask", side_effect=search), patch("collect.stamp", return_value="2026-01-02 08:10"):
            return self.fetch(*replies, settings=settings)

    def rss(self, *rows, mime="text/xml"):
        entries = "".join(f"<item><link>{link}</link><title>News</title><description>{description}</description>"
                          f"<pubDate>{date}</pubDate></item>" for link, description, date in rows)
        return response(f"<rss><channel>{entries}</channel></rss>", mime=mime)

    def test_official_rss_supplements_localized_search_and_finds_missing_article(self):
        base = "https://openai.com/index/"
        localized = "https://openai.com/ja-JP/index/known/?utm_source=home"
        first = "Wed, 31 Dec 2025 23:00:00 GMT"
        last = "Thu, 01 Jan 2026 23:00:00 GMT"
        feed = self.rss((base + "known", "", first), (base + "only", "Codex", first),
                        (base + "other", "other", first), (base + "late", "Codex", last),
                        ("https://example.org/index/other", "Codex", first))
        result = self.official("OpenAI", [localized, base + "known", "https://openai.com/index/"],
                               feed, response(FULL_TEXT), response(FULL_TEXT + " 2"), terms=[["codex"], ["tts"]])
        self.assertEqual(self.events, ["/news/rss.xml", "/index/only", "/ja-JP/index/known"])
        self.assertEqual(self.sent, [FULL_TEXT, FULL_TEXT + " 2"])
        self.assertEqual([x["posted"] for x in result["items"]], ["2026-01-01T08:00:00+09:00"] * 2)
        self.assertEqual([x["sources"] for x in result["items"]], [["公式RSS"]] * 2)
        for label in ("検索候補6件", "RSS候補5件", "候補重複4件", "対象外URL3件", "期間外1件", "RSS検索語不一致1件"):
            self.assertIn(label, result["message"])
        self.assertNotIn("codex", result["message"].lower())

    def test_deepmind_follows_only_official_article_redirect_and_retains_source(self):
        source = "https://deepmind.google/blog/example"
        target = "https://blog.google/innovation-and-ai/models-and-research/gemini-models/example/"
        entry = (source, "Codex", "Thu, 01 Jan 2026 12:00:00 GMT")
        article = '<meta property="og:type" content="article">' + FULL_TEXT
        result = self.official("Google DeepMind", [], self.rss(entry),
                               response(status=302, location=target + "?utm_source=deepmind"), response(article))
        self.assertEqual(self.events, ["/blog/rss.xml", "/blog/example", target.split("blog.google")[1]])
        self.assertEqual(result["items"][0]["url"], source)
        self.assertEqual(self.sent, [FULL_TEXT])
        category = target.removesuffix("example/")
        for metadata in ('<meta property="og:type" content="website">', ""):
            result = self.official("Google DeepMind", [], self.rss(entry),
                                   response(status=302, location=category), response(metadata + FULL_TEXT))
            self.assertFalse(self.sent)
            self.assertFalse(result["items"])
            self.assertIn("個別記事", result["message"])
        for bad in (target.replace("blog.google", "blog.google.example.org"), "https://blog.google/",
                    target.replace("https:", "http:"), "https://deepmind.google/blog/another"):
            with self.subTest(target=bad):
                result = self.official("Google DeepMind", [], self.rss(entry), response(status=302, location=bad))
                self.assertEqual(self.events, ["/blog/rss.xml", "/blog/example"])
                self.assertFalse(self.sent)
                self.assertIn("転送", result["message"])

    def test_mistral_plain_text_requires_xml_and_other_feeds_reject_it(self):
        entry = ("https://mistral.ai/news/demo/", "Codex", "Thu, 01 Jan 2026 12:00:00 GMT")
        result = self.official("Mistral AI", [], self.rss(entry, mime="text/plain"), response(FULL_TEXT))
        self.assertEqual(self.events, ["/news/rss", "/news/demo"])
        self.assertEqual(result["items"][0]["posted"], "2026-01-01T21:00:00+09:00")
        for site, data in [("Mistral AI", response("not XML", mime="text/plain")),
                           ("OpenAI", self.rss(entry, mime="text/plain")),
                           ("OpenAI", response('<!DOCTYPE rss><rss/>', mime="text/xml")),
                           ("OpenAI", response(status=302, location="/news/other"))]:
            with self.subTest(site=site):
                result = self.official(site, [], data)
                self.assertIn("公式RSS失敗", result["message"])
                self.assertEqual(len(self.events), 1)
                self.assertFalse(self.sent)

    def test_rss_failure_keeps_web_results_and_disabled_rss_never_connects(self):
        link = "https://openai.com/index/article"
        html = '<meta property="article:published_time" content="2026-01-01T12:00Z">' + FULL_TEXT
        result = self.official("OpenAI", [link], response(status=503), response(html))
        self.assertEqual(self.sent, [FULL_TEXT])
        self.assertIn("公式RSS失敗", result["message"])
        result = self.official("OpenAI", [link], response(status=429))
        self.assertEqual(self.events, ["/news/rss.xml"])
        self.assertIn("アクセス制限による見送り1件", result["message"])
        result = self.official("OpenAI", [link], response(html), enabled=False)
        self.assertEqual(self.events, ["/index/article"])
        self.assertNotIn("RSS候補", result["message"])

    def test_three_failed_rss_pages_keep_search_hits_but_429_stops_the_host(self):
        base = "https://openai.com/index/"
        entries = [(base + name, "codex", "Thu, 01 Jan 2026 12:00:00 GMT") for name in "abcd"]
        article = '<meta property="article:published_time" content="2026-01-01T12:00Z">' + FULL_TEXT
        result = self.official("OpenAI", [base + "web"], self.rss(*entries),
                               response(status=404), response(status=404), response(status=404), response(article))
        self.assertEqual(len(self.events), 5)
        self.assertEqual(self.events[-1], "/index/web")
        self.assertEqual(self.sent, [FULL_TEXT])
        self.assertIn("RSS本文失敗による見送り1件", result["message"])
        self.official("OpenAI", [base + "web"], self.rss(*entries), response(status=429))
        self.assertEqual(len(self.events), 2)
        self.assertFalse(self.sent)

    def test_anthropic_document_move_does_not_consume_the_failure_budget(self):
        old = "https://www.anthropic.com/engineering/claude-code-best-practices"
        docs = "https://code.claude.com/docs/en/best-practices"
        news = "https://www.anthropic.com/news/"
        html = '<meta property="article:published_time" content="2026-01-01T12:00Z">' + FULL_TEXT
        for source in (old, old.replace("www.", "")):
            for target in (docs, docs + "/"):
                with self.subTest(source=source, target=target):
                    links = [news + "a", news + "b", source, news + "c"]
                    result = self.official("Anthropic", links,
                                           response(status=503), response(status=404),
                                           response(status=308, location=target), response("Documentation " + html),
                                           response(html))
                    metrics = result["metrics"]["Anthropic"]
                    self.assertEqual(metrics["failures"], 2)
                    self.assertEqual(metrics["stats"]["対象外URL"], 1)
                    self.assertEqual([i["url"] for i in result["items"]], [news + "c"])
                    self.assertEqual(self.sent, [FULL_TEXT])
                    self.assertNotIn(collect.identify(source), result["articleFailures"])

    def test_other_anthropic_redirects_still_fail(self):
        old = "https://www.anthropic.com/engineering/claude-code-best-practices"
        docs = "https://code.claude.com/docs/en/best-practices"
        for source, target in [(old + "-other", docs), (old, docs + "-other"),
                               (old, docs.replace("claude.com", "claude.com.example"))]:
            with self.subTest(source=source, target=target):
                result = self.official("Anthropic", [source], response(status=308, location=target),
                                       response(FULL_TEXT))
                self.assertEqual(result["metrics"]["Anthropic"]["failures"], 1)
                self.assertEqual(result["articleFailures"][collect.identify(source)]["reason"], "転送先の検証に失敗")
                self.assertFalse(self.sent)

    def test_search_diagnostics_distinguish_empty_and_excluded_results(self):
        empty = self.official("X", [])
        excluded = self.official("X", ["https://x.com/account", "https://other.example/path"])
        self.assertIn("検索候補0件", empty["message"])
        self.assertIn("検索候補2件", excluded["message"])
        self.assertIn("対象外URL2件", excluded["message"])
        self.assertEqual(self.events, [])
        html = '<meta property="article:published_time" content="2026-01-01T12:00Z">' + FULL_TEXT
        result = self.official("Anthropic", ["https://www.anthropic.com/news/" + k for k in "abcd"],
                               response(html + " omitted"), response(html), response(html), response(html),
                               exclude=["omitted"])
        self.assertEqual(len(self.sent), 2)
        self.assertIn("除外語1件", result["message"])
        self.assertIn("登録上限1件", result["message"])

    def test_note_tags_merge_with_search_and_respect_daily_window(self):
        url = "https://note.com/dev/n/n000000000001"
        start, end = "Thu, 01 Jan 2026 08:00:00 +0900", "Fri, 02 Jan 2026 08:00:00 +0900"
        first = self.rss((url + "?source=rss", "", start), (url[:-1] + "2", "", end),
                         ("https://other.example/dev/n/n000000000003", "", start))
        second = self.rss((url + "/", "", start), (url[:-1] + "4", "", start))
        settings = dict(sites=["note"], terms=[["python"]], exclude=[], noteTags=[["Python"], ["音声"]])
        with patch("discovery.ask") as ask, patch("discovery.search_links", return_value=[
                dict(url=url + "#source", title="hit")]):
            result = self.fetch(first, second, response('<div id="note-body">' + FULL_TEXT + '</div>'),
                                response('<div id="note-body">' + FULL_TEXT + ' 2</div>'), settings=settings)
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(self.events, ["/hashtag/Python/rss", "/hashtag/%E9%9F%B3%E5%A3%B0/rss",
                                       "/dev/n/n000000000001", "/dev/n/n000000000004"])
        self.assertEqual(self.sent, [FULL_TEXT, FULL_TEXT + " 2"])
        self.assertEqual([p["posted"] for p in result["items"]], ["2026-01-01T08:00:00+09:00"] * 2)
        self.assertEqual(result["items"][0]["sources"], ["note タグ「Python」", "note タグ「音声」"])
        stats = result["metrics"]["note"]["stats"]
        self.assertEqual((stats["RSS候補"], stats["期間外"], stats["対象外URL"], stats["候補重複"]), (5, 1, 1, 2))

    def test_note_rss_date_survives_search_order_changed_by_rss_addition(self):
        shared = "https://note.com/dev/n/n000000000001"
        other = "https://note.com/dev/n/n000000000002"
        stamp = "Thu, 01 Jan 2026 09:00:00 +0900"
        rss = self.rss((other, "", stamp), (shared, "", stamp))
        settings = dict(sites=["note"], terms=[["python"], ["tts"]], exclude=[], noteTags=[["Python"]])
        html = '<div id="note-body">' + FULL_TEXT + '</div>'
        with patch("collect.search", side_effect=lambda *a, **kw: [dict(url=shared, title="result")]):
            result = self.fetch(rss, response(html), response(html), settings=settings)
        self.assertEqual(self.events, ["/hashtag/Python/rss", "/dev/n/n000000000002", "/dev/n/n000000000001"])
        self.assertEqual([p["url"] for p in result["items"]], [other, shared])
        self.assertEqual(result["items"][1]["posted"], "2026-01-01T09:00:00+09:00")
        self.assertEqual(result["items"][1]["sources"], ["note タグ「Python」"])
        self.assertEqual(len(self.sent), 2)

    def test_note_tags_interleave_newest_first_with_shared_limits(self):
        def group(start):
            return self.rss(*[(f"https://note.com/dev/n/n{i:012d}", "", f"Thu, 01 Jan 2026 12:{i:02d}:00 +0900")
                              for i in range(start, start + 5)])

        for expanded, limit in [(False, 2), (True, 10)]:
            settings = dict(sites=["note"], terms=[], exclude=[], expanded=expanded, noteTags=[["A"], ["B"], ["C"]])
            with patch("discovery.ask") as ask:
                result = self.fetch(group(0), group(10), group(20),
                                    *(response('<div id="note-body">' + FULL_TEXT + '</div>') for _ in range(10)),
                                    settings=settings)
            ask.assert_not_called()
            self.assertEqual([int(path[-2:]) for path in self.events[3:]], [4, 14, 24, 3, 13, 23, 2, 12, 22, 1])
            self.assertEqual(len(result["items"]), limit)
            self.assertEqual(len(self.sent), limit)
            self.assertIn("RSS候補上限5件", result["message"])

    def test_note_priority_applies_before_body_and_registration_limits(self):
        # The oldest guides would miss even the body limit in chronological order.
        rows = [("Ｇｅｍｉｎｉの性能比較", ""), ("画像生成の手順", ""),
                ("Claude Code", "導入の記録"), ("今日の記録", "<b>Python</b>で自動化"),
                ("買い物", '<a href="/python">設定</a>')] + [("日記", "")] * 7
        xml = "".join(f"<item><link>https://note.com/dev/n/n{i:012d}</link><title>{title}</title>"
                      f"<description><![CDATA[{text}]]></description>"
                      f"<pubDate>Thu, 01 Jan 2026 10:{i:02d}:00 +0900</pubDate></item>"
                      for i, (title, text) in enumerate(rows))
        for expanded, limit in [(False, 2), (True, 10)]:
            settings = dict(sites=["note"], terms=[], exclude=[], expanded=expanded, noteTags=[["Gemini"]])
            rss = response("<rss><channel>" + xml + "</channel></rss>", mime="text/xml")
            with patch("discovery.ask") as ask:
                result = self.fetch(rss, *(response(f'<div id="note-body">{FULL_TEXT} {i}</div>')
                                           for i in range(10)), settings=settings)
            ask.assert_not_called()
            expected = [1, 0, 2, 3, 11, 10, 9, 8, 7, 6]
            self.assertEqual([int(path[-2:]) for path in self.events[1:]], expected)
            self.assertEqual([int(p["url"][-2:]) for p in result["items"]], expected[:limit])
            self.assertCountEqual(self.sent, [f"{FULL_TEXT} {i}" for i in range(limit)])
            self.assertEqual(result["metrics"]["note"]["stats"]["RSS候補上限"], 2)

    def test_note_priority_distinguishes_short_names_from_ordinary_words(self):
        titles = ["Floralアレンジの作り方", "LoRA trainingの手順", "SageAttentionの速度比較"]
        entries = "".join(f"<item><link>https://note.com/dev/n/n{i:012d}</link><title>{title}</title>"
                          f"<pubDate>Thu, 01 Jan 2026 10:{30-i:02d}:00 +0900</pubDate></item>"
                          for i, title in enumerate(titles))
        settings = dict(sites=["note"], terms=[], exclude=[], noteTags=[["画像生成"]])
        rss = response(f"<rss><channel>{entries}</channel></rss>", mime="text/xml")
        result = self.fetch(rss, *(response(f'<div id="note-body">{FULL_TEXT}</div>') for _ in titles),
                            settings=settings)
        self.assertEqual([p["url"][-1] for p in result["items"]], ["1", "2"])

    def test_note_rss_priority_preserves_search_position_and_duplicate_sources(self):
        urls = [f"https://note.com/dev/n/n{i:012d}" for i in range(3)]
        rss = self.rss((urls[0], "雑記", "Thu, 01 Jan 2026 12:00:00 +0900"),
                       (urls[1], "検索にもある記事", "Thu, 01 Jan 2026 11:00:00 +0900"),
                       (urls[2], "Geminiを比較", "Thu, 01 Jan 2026 10:00:00 +0900"))
        settings = dict(sites=["note"], terms=["Gemini"], exclude=[], noteTags=[["Gemini"]])
        with patch("collect.search", return_value=[dict(url=urls[1], title="検索結果")]):
            result = self.fetch(rss, *(response(f'<div id="note-body">{FULL_TEXT} {i}</div>')
                                       for i in range(3)), settings=settings)
        self.assertEqual([i["url"] for i in result["items"]], [urls[2], urls[1]])
        self.assertEqual(result["items"][1]["sources"], ["note タグ「Gemini」"])
        self.assertEqual(self.events.count("/dev/n/n000000000001"), 1)
        self.assertCountEqual(self.sent, [FULL_TEXT + " 0", FULL_TEXT + " 2"])

    def test_note_hourly_ranks_within_each_row_and_keeps_unmatched_articles(self):
        urls = [f"https://note.com/dev/n/n{i:012d}" for i in range(5)]
        titles = ["雑記", "Geminiの比較", "Pythonの導入手順", "作品紹介", "画像生成の速度を実測"]

        def rss(indices):
            entries = "".join(f"<item><link>{urls[i]}</link><title>{titles[i]}</title>"
                              f"<pubDate>Thu, 01 Jan 2026 10:{30-i:02d}:00 +0900</pubDate></item>"
                              for i in indices)
            return dict(xml=f"<rss><channel>{entries}</channel></rss>")

        settings = dict(sites=["note"], terms=[], exclude=[], noteTags=[["Gemini", "Python"], ["画像生成"]])
        state = dict(items=[dict(key=collect.identify(urls[1]), url=urls[1])], removed=[])
        with (patch("periods.stamp", return_value="2026-01-01 11:00"),
              patch("collect.preview", side_effect=[rss([0, 1]), rss([2]), rss([3, 4])]),
              patch("collect.preview_note", side_effect=lambda url: dict(
                  url=url, title="記事", text=FULL_TEXT, fullText=True, posted="")) as read,
              patch("collect.summarize", return_value=dict(summary="done", tags=[])) as summarize):
            result = collect.collect(settings, state, lambda: True, new_only=True)
        expected = [urls[2], urls[4], urls[0], urls[3]]
        self.assertEqual([call.args[0] for call in read.call_args_list], expected)
        self.assertEqual([item["url"] for item in result["items"]], expected)
        self.assertEqual(summarize.call_count, 4)

    def test_note_hourly_skips_deleted_and_saved_before_sharing_the_body_limit(self):
        urls = [f"https://note.com/dev/n/n{i:012d}" for i in range(21)]
        entries = [f"<item><link>{url}</link><pubDate>Thu, 01 Jan 2026 10:{30-i:02d}:00 +0900</pubDate></item>"
                   for i, url in enumerate(urls)]
        def rss(rows):
            return dict(xml="<rss><channel>" + "".join(rows) + "</channel></rss>")

        settings = dict(sites=["note"], terms=[], exclude=[], noteTags=[["Python"], ["TTS"]])
        state = dict(items=[dict(key=collect.identify(u), url=u) for u in urls[:5]],
                     removed=[collect.identify(u) for u in urls[5:10]])
        with (patch("periods.stamp", return_value="2026-01-01 11:00"),
              patch("collect.preview", side_effect=[rss(entries[:11]), rss(entries[11:])]),
              patch("collect.preview_note", side_effect=lambda url: dict(url=url, title="T", text=FULL_TEXT,
                                                                         fullText=True, posted="")) as read,
              patch("collect.summarize", return_value=dict(summary="done", tags=[]))):
            result = collect.collect(settings, state, lambda: True, new_only=True)
        self.assertEqual([c.args[0] for c in read.call_args_list], urls[10:20])
        self.assertEqual([p["url"] for p in result["items"]], urls[10:20])
        self.assertEqual(result["metrics"]["note"]["skippedBodies"], 5)
        self.assertIn("削除済み5件", result["message"])

    def test_note_feed_failure_isolated_but_429_stops_note(self):
        url = "https://note.com/dev/n/n000000000001"
        settings = dict(sites=["note"], terms=[], exclude=[], noteTags=[["A", "B", "C"]])
        rss = self.rss((url, "", "Thu, 01 Jan 2026 10:00:00 +0900"))
        result = self.fetch(response(status=302, location="https://note.com/other/rss"), rss, self.rss(),
                            response('<div id="note-body">' + FULL_TEXT + '</div>'), settings=settings)
        self.assertEqual(self.events, ["/hashtag/A/rss", "/hashtag/B/rss", "/hashtag/C/rss", "/dev/n/n000000000001"])
        self.assertEqual(result["metrics"]["note"]["failures"], 1)
        self.assertEqual(self.sent, [FULL_TEXT])
        self.assertIn("配信と件数上限", result["message"])
        settings["terms"] = ["python"]
        with patch("collect.search", return_value=[dict(url=url, title="hit")]):
            result = self.fetch(self.rss(), response(status=429), settings=settings)
        self.assertEqual(self.events, ["/hashtag/A/rss", "/hashtag/B/rss"])
        self.assertIn("HTTP 429", result["message"])
        self.assertFalse(self.sent)

    def test_note_body_rate_limit_keeps_rss_date_and_stops_reads(self):
        settings = dict(sites=["note"], terms=[], exclude=[], noteTags=[["Python"]])
        date = "Thu, 01 Jan 2026 09:00:00 +0900"
        rss = self.rss(*[(f"https://note.com/dev/n/n{i:012d}", "", date) for i in range(2)])
        result = self.fetch(rss, response(status=429), settings=settings)
        self.assertEqual(self.events, ["/hashtag/Python/rss", "/dev/n/n000000000000"])
        failure, = result["articleFailures"].values()
        self.assertEqual(failure["posted"], "2026-01-01T09:00:00+09:00")
        self.assertEqual(failure["retry"], "RSSでは自動再試行なし")
        self.assertFalse(self.sent)

    def test_note_invalid_tag_list_never_opens_a_connection(self):
        for rows in [["Python"], [["A"], ["../other"]], [["a"] * 9], [["A"]] * 4, [["x?y"]]]:
            settings = dict(sites=["note"], terms=[], exclude=[], noteTags=rows)
            result = self.fetch(settings=settings)
            self.assertEqual(self.events, [])
            self.assertEqual(result["metrics"]["note"]["failures"], 1)

    def test_note_filters_before_limit_and_reads_only_one_public_body(self):
        url = "https://note.com/dev_team/n/n012345abcdef"
        hits = ["https://note.com/dev_team", "https://note.com/hashtag/python",
                url + "/edit", url.replace("note.com", "other.example"), url.replace("https:", "http:"),
                url.replace("note.com", "user@note.com"), url.replace("note.com", "note.com:9000")]
        hits += [url + f"/?source={i}#section" for i in range(12)] + [url, url[:-1] + "0"]
        html = ('<title>Python</title><script type="application/ld+json">'
                '{"datePublished":"2026-01-01T15:00:00.000Z","dateModified":"2026-01-02T17:00:00Z"}'
                '</script>メニュー<div id="note-body"><div>' + FULL_TEXT + '</div></div>関連記事')
        settings = dict(sites=["note"], terms=["python"], exclude=[])
        with (patch("discovery.ask") as ask,
              patch("discovery.search_links", return_value=[dict(url=u, title="Python") for u in hits])):
            result = self.fetch(response(html), response(status=302, location=url), settings=settings)
        self.assertEqual(ask.call_args.kwargs["search_term"], "python")
        self.assertEqual(ask.call_args.kwargs["search_domains"], ["note.com"])
        self.assertEqual(self.events, ["/dev_team/n/n012345abcdef", "/dev_team/n/n012345abcde0"])
        self.assertEqual(self.sent, [FULL_TEXT])
        page, = result["items"]
        self.assertEqual((page["s"], page["url"], page["posted"]), ("note", url, "2026-01-02T00:00:00+09:00"))
        self.assertTrue(page["fullText"])
        failure, = result["articleFailures"].values()
        self.assertEqual(failure["url"], url[:-1] + "0")
        self.assertIn("転送", failure["reason"])

    def test_note_excerpt_exclusion_unknown_and_out_of_period(self):
        urls = [f"https://note.com/dev/n/n00000000000{i}" for i in range(4)]
        def meta(posted):
            return f'<meta property="article:published_time" content="{posted}">'

        date = meta("2026-01-01T08:00+09:00")
        body = '<div id="note-body">' + FULL_TEXT + '</div>'
        with patch("collect.search", return_value=[dict(url=u) for u in urls]):
            result = self.fetch(response(date + f'<meta name="description" content="{FULL_TEXT}">'),
                                response(date + body.replace("full", "excluded")),
                                response('<meta property="article:modified_time" content="2026-01-01T12:00Z">' + body),
                                response(meta("2026-01-02T08:00+09:00") + body),
                                settings=dict(sites=["note"], terms=["AI"], exclude=["excluded"]))
        self.assertEqual(self.sent, [FULL_TEXT])
        page, = result["items"]
        self.assertTrue(page["excerpt"])
        self.assertEqual(page["url"], urls[0])
        unknown, = result["undated"].values()
        self.assertEqual(unknown["url"], urls[2])

    def test_recovery_uses_full_text_once_for_duplicate_links(self):
        for error in (TimeoutError(), ConnectionResetError(), ConnectionRefusedError(),
                      ConnectionAbortedError(), BrokenPipeError(), socket.gaierror(socket.EAI_AGAIN, "again")):
            with self.subTest(error=error):
                result = self.fetch(feed("aa"), error, article())
                self.assertEqual(self.events, ["/tags/python/feed", "/example/items/a", 1, "/example/items/a"])
                self.assertEqual(self.sent, [FULL_TEXT])
                page, = result["items"]
                self.assertTrue(page["fullText"])
                self.assertFalse(page["excerpt"])
                self.assertEqual(page["text"], FULL_TEXT)
                self.assertEqual(page["summary"], "summary " + FULL_TEXT)
                self.assertEqual(result["sites"]["Qiita"]["errors"], "")
                self.assertIn("再試行1件・うち回復1件", result["sites"]["Qiita"]["details"])

    def test_interrupted_transfer_discards_partial_text_before_retry(self):
        def transfer(header, body):
            sock = Mock()
            sock.makefile.return_value = io.BytesIO(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n" + header + b"\r\n\r\n" + body)
            reply = http.client.HTTPResponse(sock)
            self.addCleanup(reply.close)
            reply.begin()
            return reply

        partial = b'<div class="mdContent-inner">This partial text is long enough to summarize.'
        full = f'<div class="mdContent-inner">{FULL_TEXT}</div>'.encode()
        for header, prefix in ((b"Transfer-Encoding: chunked", b"1000\r\n"), (b"Content-Length: 4096", b"")):
            with self.subTest(header=header):
                result = self.fetch(feed("a"), transfer(header, prefix + partial),
                                    transfer(b"Content-Length: %d" % len(full), full))
                self.assertEqual(self.events, ["/tags/python/feed", "/example/items/a", 1, "/example/items/a"])
                self.assertEqual(self.sent, [FULL_TEXT])
                self.assertEqual(result["items"][0]["text"], FULL_TEXT)
                self.assertEqual(result["sites"]["Qiita"]["errors"], "")

    def test_retry_counts_survive_reload_without_changing_previous_history(self):
        result = self.fetch(feed("abbc"), article(), TimeoutError(), article(), TimeoutError(), TimeoutError())
        self.assertEqual(self.events, ["/tags/python/feed", "/example/items/a", "/example/items/b",
                                       1, "/example/items/b", "/example/items/c", 1, "/example/items/c"])
        self.assertCountEqual(self.sent, [FULL_TEXT, FULL_TEXT, "excerpt c"])
        old = dict(stamp="2026-01-01 08:00", message="取得1件")
        settings = dict(sites=["Qiita"], terms=[], exclude=[],
                        feeds=[dict(kind="qiitaTags", name="python", limit=5)])
        state = dict(settings=dict(daily=settings), items=[], removed=[], runs=[old],
                     siteStatus=dict(Qiita=dict(lastSuccess=old["stamp"])))
        with tempfile.TemporaryDirectory() as home, patch.object(app, "HOME", Path(home)):
            app.store("save", dict(version=0, state=state))
            app.store("daily", dict(settings=settings, today="2026-01-02", result=result))
            saved = app.store("load", {})["state"]
        latest = saved["siteStatus"]["Qiita"]
        self.assertFalse(latest["success"])
        self.assertEqual(latest["lastSuccess"], old["stamp"])
        expected = "取得失敗1件・再試行2件・うち回復1件"
        self.assertIn(expected, latest["details"])
        self.assertIn(expected, saved["runs"][0]["message"])
        self.assertEqual(saved["runs"][1:], [old])

    def test_retry_counts_are_separate_for_each_site(self):
        settings = dict(sites=["Qiita", "Zenn"], terms=[], exclude=[], feeds=[
            dict(kind="qiitaTags", name="python", limit=1),
            dict(kind="zennTopics", name="python", limit=1)])
        replies = [feed("a"), TimeoutError(), article(),
                   feed("b", "https://zenn.dev/example/articles/"), article("znc")]
        result = self.fetch(*replies, settings=settings)
        self.assertEqual(self.events, ["/tags/python/feed", "/example/items/a", 1, "/example/items/a",
                                       "/topics/python/feed", "/example/articles/b"])
        self.assertIn("再試行1件・うち回復1件", result["sites"]["Qiita"]["details"])
        self.assertIn("再試行0件・うち回復0件", result["sites"]["Zenn"]["details"])
        self.assertTrue(all(report["success"] for report in result["sites"].values()))

    def test_invalid_second_response_is_not_a_recovery(self):
        result = self.fetch(feed("a"), TimeoutError(), response(status=302, location="/example/items/b"), article())
        self.assertEqual(self.sent, ["excerpt a"])
        self.assertIn("取得失敗1件・再試行1件・うち回復0件", result["sites"]["Qiita"]["details"])

    def test_second_failure_counts_only_final_reason(self):
        for second, reason in ((TimeoutError(), "公開ページへの接続に失敗しました。"),
                               (http.client.IncompleteRead(b""), "公開ページへの接続に失敗しました。"),
                               (response(status=404), "ページを取得できません（HTTP 404）。")):
            with self.subTest(reason=reason):
                result = self.fetch(feed("a"), ConnectionResetError(), second)
                self.assertEqual(self.events, ["/tags/python/feed", "/example/items/a", 1, "/example/items/a"])
                self.assertEqual(self.sent, ["excerpt a"])
                self.assertTrue(result["items"][0]["excerpt"])
                self.assertEqual(result["sites"]["Qiita"]["errors"],
                                 f"Qiita タグ「python」 本文取得失敗1件（{reason}）")

    def test_http_certificate_and_content_errors_do_not_retry(self):
        for failure in (response(status=404), response(status=503), ssl.SSLCertVerificationError(),
                        OSError(), socket.gaierror(socket.EAI_NONAME, "not found"), response("short")):
            with self.subTest(failure=failure):
                result = self.fetch(feed("a"), failure)
                self.assertEqual(self.events, ["/tags/python/feed", "/example/items/a"])
                self.assertEqual(self.sent, ["excerpt a"])
                self.assertIn("取得失敗1件・再試行0件・うち回復0件", result["sites"]["Qiita"]["details"])

    def test_article_diagnostics_retain_category_without_raw_exception_or_recovered_urls(self):
        result = self.fetch(feed("abc"), ssl.SSLCertVerificationError("private details"),
                            TimeoutError(), response(status=503), ConnectionResetError(), article())
        failed = list(result["articleFailures"].values())
        self.assertEqual([f["url"] for f in failed], ["https://qiita.com/example/items/a",
                                                    "https://qiita.com/example/items/b"])
        self.assertEqual(failed[0]["day"], "2026-01-01")
        self.assertIn("SSLCertVerificationError", failed[0]["reason"])
        self.assertIn("該当せず", failed[0]["retry"])
        self.assertEqual(failed[1]["reason"], "HTTP 503")
        self.assertIn("1回再試行", failed[1]["retry"])
        self.assertNotIn("private details", str(result))
        self.assertNotIn("excerpt", str(failed))

    def test_description_is_still_saved_but_does_not_resolve_a_failed_body(self):
        description = "A long description of the article, not its full text."
        result = self.fetch(feed("a"), TimeoutError(), response(f'<meta name="description" content="{description}">'))
        self.assertEqual(self.sent, [description])
        self.assertTrue(result["items"][0]["excerpt"])
        self.assertEqual(result["recovered"], [])
        failure, = result["articleFailures"].values()
        self.assertIn("本文", failure["reason"])
        self.assertIn("再試行1件・うち回復0件", result["sites"]["Qiita"]["details"])

    def test_manual_retry_blocks_redirect_before_second_connection(self):
        with (patch("reader.subprocess.run", side_effect=run_reader),
              patch("reader.address"), patch("reader.socket.create_connection"),
              patch("reader.ssl.create_default_context"), patch("reader.http.client.HTTPConnection") as conn):
            conn.return_value.getresponse.return_value = response(status=302, location="https://zenn.dev/")
            with self.assertRaisesRegex(ValueError, "転送先"):
                reader.preview("https://qiita.com/example/items/a", same_article=True)
            self.assertEqual(conn.return_value.request.call_count, 1)

    def test_wrong_redirect_target_does_not_retry(self):
        result = self.fetch(feed("a"), response(status=302, location="/example/items/b"), article())
        self.assertEqual(self.events, ["/tags/python/feed", "/example/items/a", "/example/items/b"])
        self.assertEqual(self.sent, ["excerpt a"])
        self.assertIn("転送先", result["sites"]["Qiita"]["errors"])

    def test_rate_limit_stops_later_body_requests_even_on_retry(self):
        for retry in (False, True):
            with self.subTest(retry=retry):
                replies = [TimeoutError()] if retry else []
                result = self.fetch(feed("ab", "https://zenn.dev/example/articles/"), *replies,
                                    response(status=429), site="Zenn")
                expected = ["/topics/python/feed", "/example/articles/a"]
                self.assertEqual(self.events, expected + ([1, "/example/articles/a"] if retry else []))
                self.assertEqual(self.sent, ["excerpt a", "excerpt b"])
                self.assertEqual(result["limitedSites"], ["Zenn"])
                counts = "再試行1件・うち回復0件" if retry else "再試行0件・うち回復0件"
                self.assertIn("取得失敗2件・" + counts, result["sites"]["Zenn"]["details"])

    def test_settings_changed_during_wait_stops_collection(self):
        settings = {"enabled": True}
        result = self.fetch(feed("ab"), TimeoutError(), waiting=settings.clear, current=lambda: bool(settings))
        self.assertEqual(self.events, ["/tags/python/feed", "/example/items/a", 1])
        self.assertEqual(result["items"], [])
        self.assertEqual(self.sent, [])
        self.assertIn("再試行0件・うち回復0件", result["sites"]["Qiita"]["details"])

    def test_deletion_during_wait_skips_only_deleted_article(self):
        removed = set()
        result = self.fetch(feed("ab"), TimeoutError(), article(), deleted=removed.__contains__,
                            waiting=lambda: removed.add("https://qiita.com/example/items/a"))
        self.assertEqual(self.events, ["/tags/python/feed", "/example/items/a", 1, "/example/items/b"])
        self.assertEqual(self.sent, [FULL_TEXT])
        self.assertEqual([page["url"] for page in result["items"]], ["https://qiita.com/example/items/b"])
        self.assertEqual(result["sites"]["Qiita"]["errors"], "")
        self.assertIn("再試行0件・うち回復0件", result["sites"]["Qiita"]["details"])

    def test_feed_itself_is_not_retried(self):
        result = self.fetch(TimeoutError())
        self.assertEqual(self.events, ["/tags/python/feed"])
        self.assertEqual(result["failedFeeds"], ["https://qiita.com/tags/python/feed"])
        self.assertEqual(result["items"], [])
