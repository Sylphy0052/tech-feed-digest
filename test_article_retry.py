"""Exercise the retry API with isolated storage and no public requests."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
from collect import identify
from discovery import UsageLimitError
from reader import RateLimited


def url(name):
    return "https://qiita.com/example/items/" + name


def page(name):
    return dict(url=url(name), title=name, text="本文 " + name, fullText=True, posted="")


class ArticleRetry(unittest.TestCase):
    def mock(self, name, **kwargs):
        p = patch(name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.mock("app.HOME", new=Path(home.name))
        self.mock("periods.stamp", return_value="2026-12-19 08:05")
        self.settings = dict(sites=["Qiita"], feeds=[dict(kind="qiitaTags", name="python", limit=5)],
                             time="08:00", terms=[], exclude=[], publicTermsOnly=True)
        old = dict(page("a"), key=identify(url("a")), date="2026-12-18", time="15:00", text="元の本文",
                   tags=[], summary="元の要約", saved=[], history=[{"question": "質問"}], star=True,
                   posted="2026-12-18T09:00+09:00", s="Qiita")
        state = dict(items=[old], removed=[], runs=[], settings=dict(daily=self.settings, exclude=[]))
        app.store("save", dict(state=state, version=0))
        xml = "<feed>" + "".join(
            f"<entry><link href='{url(name)}'/><published>2026-12-18T09:00+09:00</published></entry>"
            for name in "abc") + "</feed>"
        self.feed = self.mock("feeds.preview", side_effect=[dict(xml=xml)] + [ValueError("HTTP 404")] * 3)
        # A failed explicit update leaves the previously saved full text available.
        app.api("collect", dict(daily=self.settings, checkUpdates=True))
        self.feed.reset_mock()
        self.read = self.mock("retry_articles.preview")
        self.summary = self.mock("retry_articles.summarize", return_value=dict(summary="新しい要約", tags=[]))

    def load(self):
        return app.store("load", {})

    def retry(self, names, day="2026-12-18", version=None):
        return app.api("retry-articles", dict(version=version or self.load()["version"], day=day,
                                              keys=[identify(url(name)) for name in names]))

    def test_single_and_bulk_preserve_history_and_keep_only_unresolved(self):
        self.read.return_value = page("a")
        self.assertEqual(self.retry("a")["recovered"], 1)
        self.read.assert_called_once_with(url("a"), check_length=True, same_article=True)
        self.summary.assert_called_once()
        self.feed.assert_not_called()
        state = self.load()["state"]
        self.assertEqual(len(state["items"]), 3)
        a = next(x for x in state["items"] if x["url"] == url("a"))
        self.assertEqual((a["summary"], a["text"], a["date"], a["time"]),
                         ("新しい要約", "本文 a", "2026-12-18", "15:00"))
        self.assertTrue(a["star"])
        self.assertEqual(a["history"], [{"question": "質問"}])
        self.read.side_effect = [ValueError("HTTP 503"), page("c")]
        self.assertEqual(self.retry("bc")["recovered"], 1)
        state = self.load()["state"]
        self.assertEqual(list(state["articleFailures"]), [identify(url("b"))])
        self.assertEqual(state["articleFailures"][identify(url("b"))]["reason"], "HTTP 503")
        self.assertEqual(len(state["items"]), 3)
        self.assertEqual(len(state["runs"]), 1)
        self.assertNotIn("lastDaily", state)

    def test_legacy_retry_never_treats_creation_as_publication(self):
        snapshot = self.load()
        # Only a had been saved before the failures were recorded.
        snapshot["state"]["items"] = [i for i in snapshot["state"]["items"] if i["url"] == url("a")]
        for entry in snapshot["state"]["articleFailures"].values():
            entry.pop("qiitaPublished", None)
            entry.update(posted="2026-10-31T12:00+09:00", day="2026-10-31")
        app.store("retry", snapshot)
        self.mock("retry_articles.stamp", return_value="2026-12-20 08:10")
        self.read.side_effect = [dict(page("a"), text="元の本文"), page("b"), ValueError("HTTP 503"),
                                 dict(page("b"), posted="2026-12-19T09:00+09:00")]
        self.assertEqual(self.retry("abc", day="2026-10-31")["recovered"], 1)
        state = self.load()["state"]
        self.assertEqual([i["posted"] for i in state["items"]], ["2026-12-18T09:00+09:00"])
        self.assertEqual(state["articleFailures"][identify(url("b"))]["reason"], "投稿時刻不明")
        for name in "bc":
            entry = state["articleFailures"][identify(url(name))]
            self.assertEqual((entry["posted"], entry["day"], entry["dayFromRetry"]), ("", "2026-12-20", True))
        self.summary.assert_not_called()
        self.assertEqual(self.retry("b", day="2026-12-20")["recovered"], 1)
        self.assertEqual(self.load()["state"]["items"][0]["posted"], "2026-12-19T09:00+09:00")

    def test_unchanged_body_does_not_trigger_summary(self):
        self.read.return_value = dict(page("a"), text="元の本文")
        self.assertEqual(self.retry("a")["recovered"], 1)
        self.summary.assert_not_called()

    def test_public_search_retries_only_the_article_with_no_second_search(self):
        snapshot = self.load()
        settings = snapshot["state"]["settings"]["daily"]
        settings.update(sites=["OpenAI"], feeds=[], terms=["AI"])
        app.store("save", snapshot)
        link = "https://openai.com/index/example"
        search = self.mock("collect.search", return_value=[dict(url=link + "/?utm_source=feed")])
        self.mock("collect.preview", side_effect=ValueError("HTTP 503"))
        app.api("collect", dict(daily=settings))
        snapshot = self.load()
        key = identify(link)
        self.assertEqual(snapshot["state"]["articleFailures"][key]["url"], link)
        self.read.return_value = dict(page("new"), url=link + "/", posted="2026-12-18T09:00+09:00")
        result = app.api("retry-articles", dict(keys=[key], day="2026-12-19", version=snapshot["version"]))
        self.assertEqual(result["recovered"], 1)
        search.assert_called_once()
        self.read.assert_called_once_with(link, check_length=True, same_article=True)
        saved = self.load()["state"]
        self.assertEqual(saved["items"][0]["url"], link)
        self.assertNotIn(key, saved["articleFailures"])

    def test_anthropic_document_move_clears_only_the_old_failure(self):
        snapshot = self.load()
        settings = snapshot["state"]["settings"]["daily"]
        settings.update(sites=["Anthropic"], feeds=[], terms=["AI"])
        app.store("save", snapshot)
        old = "https://www.anthropic.com/engineering/claude-code-best-practices"
        docs = "https://code.claude.com/docs/en/best-practices"
        self.mock("collect.search", return_value=[dict(url=old)])
        read = self.mock("collect.preview", side_effect=[ValueError("HTTP 503")] + [dict(page("docs"), url=docs)] * 2)
        summarize = self.mock("collect.summarize")
        app.api("collect", dict(daily=settings))
        before = self.load()["state"]
        self.assertEqual(before["articleFailures"][identify(old)]["reason"], "HTTP 503")
        app.api("collect", dict(daily=settings))
        after = self.load()["state"]
        self.assertEqual(set(after["articleFailures"]), {identify(url(n)) for n in "abc"})
        self.assertEqual(after["items"], before["items"])
        self.assertEqual(after["runs"][1:], before["runs"])
        self.assertIn("Anthropic 取得成功", after["runs"][0]["message"])
        self.assertIn("対象外URL1件", after["runs"][0]["message"])
        self.assertEqual(app.api("search", dict(site="Anthropic", query="AI")), {"results": [], "failure": ""})
        self.assertEqual(read.call_count, 3)
        summarize.assert_not_called()

    def test_note_daily_search_retry_and_skip_saved_article(self):
        snapshot = self.load()
        settings = snapshot["state"]["settings"]["daily"]
        settings.update(sites=["note"], feeds=[], terms=["AI"])
        app.store("save", snapshot)
        self.assertEqual(app.feed_sites(settings), [])
        link = "https://note.com/info/n/n0123456789ab"
        self.mock("collect.search", return_value=[dict(url=link + "?from=test#top")])
        read = self.mock("collect.preview", side_effect=ValueError("HTTP 503"))
        app.api("collect", dict(daily=settings))
        snapshot = self.load()
        key = identify(link)
        self.assertEqual(snapshot["state"]["articleFailures"][key]["url"], link)
        self.read.return_value = dict(page("note"), url=link, posted="2026-12-18T09:00+09:00")
        app.api("retry-articles", dict(keys=[key], day="2026-12-19", version=snapshot["version"]))
        saved = self.load()["state"]["items"][0]
        self.assertEqual((saved["s"], saved["url"], saved["posted"]), ("note", link, "2026-12-18T09:00+09:00"))
        self.summary.assert_called_once()
        app.api("collect", dict(daily=settings))
        self.assertEqual(app.api("search", dict(site="note", query="AI"))["results"], [])
        read.assert_called_once_with(link, same_article=True)

    def test_hourly_failures_survive_until_a_later_full_read(self):
        xml = ("<feed><entry><link href='" + url("next") + "'/>"
               "<published>2026-12-19T09:00+09:00</published></entry></feed>")
        self.feed.side_effect = [dict(xml=xml), ValueError("HTTP 503")]
        result = app.collect_saved(self.load()["state"], self.settings, hourly=True, scheduled=True)
        app.store("daily", dict(settings=self.settings, today=None, hourly=True, result=result))
        key = identify(url("next"))
        self.assertEqual(self.load()["state"]["articleFailures"][key]["day"], "2026-12-19")
        self.feed.side_effect = [dict(xml=xml), page("next")]
        self.mock("collect.summarize", return_value=dict(summary="要約", tags=[]))
        app.api("collect", dict(daily=self.settings, period=dict(first="2026-12-19", last="2026-12-19", basis="posted")))
        self.assertNotIn(key, self.load()["state"]["articleFailures"])

    def test_search_and_history_keep_description_only_articles_unresolved(self):
        snapshot = self.load()
        settings = snapshot["state"]["settings"]["daily"]
        settings.update(expanded=True, backfill=True, sites=["Qiita", "OpenAI"], terms=["AI"])
        app.store("save", snapshot)
        self.feed.side_effect = [dict(xml="<feed/>")]
        self.mock("feeds.qiita_items_page", return_value=[])
        self.mock("backfill.qiita_items_page", return_value=[
            dict(url=url("past"), created="2026-12-02T08:00+09:00")])
        self.mock("backfill.preview", return_value=dict(page("past"), fullText=False,
                                                        posted="2026-12-02T08:00+09:00"))
        link = "https://openai.com/index/example"
        self.mock("collect.search", return_value=[dict(url=link)])
        self.mock("collect.preview", return_value=dict(page("new"), url=link, fullText=False,
                                                      posted="2026-12-19T06:00+09:00"))
        for module in ("backfill", "collect"):
            self.mock(module + ".summarize", return_value=dict(summary="要約", tags=[]))
        app.store("daily", app.collect_due(settings, "2026-12-19"))
        state = self.load()["state"]
        for address in (link, url("past")):
            self.assertIn(identify(address), state["articleFailures"])
            item, = [row for row in state["items"] if row["url"] == address]
            self.assertTrue(item["excerpt"])
            self.assertEqual(item["summary"], "要約")

    def test_past_article_failure_without_publication_uses_collection_day_and_ignores_unsavable_urls(self):
        snapshot = self.load()
        settings = snapshot["state"]["settings"]["daily"]
        settings.update(expanded=True, backfill=True)
        app.store("save", snapshot)
        self.feed.side_effect = [dict(xml="<feed/>")]
        self.mock("feeds.qiita_items_page", return_value=[])
        self.mock("backfill.qiita_items_page", return_value=[
            dict(url=url(name), created="2026-12-02T08:00+09:00") for name in ("past", "x" * 3001)])
        self.mock("backfill.preview", side_effect=ValueError("HTTP 503"))
        app.store("daily", app.collect_due(settings, "2026-12-19"))
        pending = self.load()["state"]["articleFailures"]
        self.assertEqual(len(pending), 4)
        self.assertEqual(pending[identify(url("past"))]["posted"], "")
        self.assertEqual(pending[identify(url("past"))]["day"], "2026-12-19")
        self.assertEqual(pending[identify(url("past"))]["retry"], "次の巡回で再試行")

    def test_wrong_target_excerpt_and_exclusion_leave_previous_content(self):
        snapshot = self.load()
        snapshot["state"]["settings"]["exclude"] = ["本文"]
        app.store("save", snapshot)
        self.read.side_effect = [page("b"), dict(page("b"), fullText=False), page("c")]
        self.assertEqual(self.retry("abc")["recovered"], 0)
        state = self.load()["state"]
        self.assertEqual(state["items"], snapshot["state"]["items"])
        self.assertEqual(len(state["articleFailures"]), 3)
        self.summary.assert_not_called()

    def test_reject_stale_unknown_wrong_day_and_deleted_before_any_fetch(self):
        snapshot = self.load()
        for names, day in (("abx", "2026-12-18"), ("a", "2026-12-19"), ("aa", "2026-12-18")):
            with self.assertRaises(ValueError):
                self.retry(names, day)
        snapshot["state"]["articleFailures"][identify(url("x"))] = {"url": url("x")}
        snapshot["state"]["removed"].append(identify(url("b")))
        app.store("save", snapshot)
        self.assertEqual(set(self.load()["state"]["articleFailures"]), {identify(url("a")), identify(url("c"))})
        with self.assertRaises(ValueError):
            self.retry("a", version=snapshot["version"])
        with self.assertRaises(ValueError):
            self.retry("b")
        self.read.assert_not_called()
        self.summary.assert_not_called()

    def test_rate_limit_and_usage_stop_do_not_erase_the_old_article(self):
        before = self.load()["state"]["items"]
        self.read.side_effect = [RateLimited("qiita.com"), page("a")]
        self.assertEqual(self.retry("abc")["recovered"], 0)
        self.assertEqual(self.read.call_count, 1)
        self.summary.side_effect = UsageLimitError("上限")
        self.assertEqual(self.retry("abc")["stopReason"], "上限")
        self.assertEqual(self.read.call_count, 2)
        self.assertEqual(self.load()["state"]["items"], before)

    def test_concurrent_change_stops_before_send_or_write(self):
        def changed(*args, **kwargs):
            snapshot = self.load()
            snapshot["state"]["removed"].append(identify(url("a")))
            app.store("save", snapshot)
            return page("a")

        self.read.side_effect = changed
        with self.assertRaisesRegex(ValueError, "保存内容"):
            self.retry("ab")
        self.summary.assert_not_called()
        self.assertNotIn(identify(url("a")), self.load()["state"]["articleFailures"])

    def test_pending_scheduled_result_is_committed_before_latest_retry(self):
        xml = ("<feed><entry><link href='" + url("a") + "'/>"
               "<published>2026-12-18T09:00+09:00</published></entry></feed>")
        self.feed.side_effect = [dict(xml=xml), ValueError("HTTP 503")]
        pending = app.collect_due(self.settings, "2026-12-19")
        snapshot = self.load()
        with patch.object(app, "_pending_collection", pending):
            with patch.object(app, "store", side_effect=sqlite3.OperationalError("busy")):
                with self.assertRaises(sqlite3.OperationalError):
                    self.retry("a", version=snapshot["version"])
            self.assertIs(app._pending_collection, pending)
            with self.assertRaisesRegex(ValueError, "保存内容"):
                self.retry("a", version=snapshot["version"])
            self.read.assert_not_called()
            self.assertIsNone(app._pending_collection)
            self.assertEqual(self.load()["state"]["articleFailures"][identify(url("a"))]["reason"], "HTTP 503")
            self.read.return_value = page("a")
            self.assertEqual(self.retry("a")["recovered"], 1)
            app.flush_pending_collection()
            self.assertNotIn(identify(url("a")), self.load()["state"]["articleFailures"])


class OfficialRssRecovery(unittest.TestCase):
    base = "https://openai.com/index/"
    day = "2026-12-19"

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.mock("app.HOME", new=Path(home.name))
        self.mock("retry_articles.stamp", return_value="2026-12-19 08:00")
        self.mock("collect.stamp", return_value="2026-12-19 08:00")
        self.feed = self.mock("collect.preview")
        self.search = self.mock("collect.search")
        self.read = self.mock("retry_articles.preview", side_effect=lambda url, **kw: dict(page("x"), url=url))
        self.summary = self.mock("retry_articles.summarize", return_value=dict(summary="要約", tags=[]))
        daily = dict(sites=["OpenAI", "note"], terms=[["code"], ["voice"]], exclude=["広告"],
                     officialRss=True, time="08:00", publicTermsOnly=True)
        old = self.base + "saved"
        state = dict(settings=dict(daily=daily), items=[dict(url=old, key=identify(old))],
                     removed=[identify(self.base + "deleted")], runs=[])
        app.store("save", dict(version=0, state=state))
        result = dict(items=[], stamp=self.day + " 08:00", message="新着0件", metrics={},
                      calendar=dict(first=self.day, last=self.day, closed=self.day, clock="08:00"))
        self.request = dict(app.store("daily", dict(settings=daily, today=self.day, result=result)), day=self.day)
        self.feed.return_value = self.xml(self.entry("a"), self.entry("b"))

    def mock(self, name, **kwargs):
        p = patch(name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def entry(self, slug, posted="2026-12-17T23:00:00Z", title="Voice"):
        return (f"<item><link>{self.base}{slug}</link><title>{title}</title>"
                f"<pubDate>{posted}</pubDate></item>")

    def xml(self, *rows):
        return dict(xml="<rss><channel>" + "".join(rows) + "</channel></rss>")

    def preview(self):
        return app.api("rss-preview", self.request)["entries"]

    def recover(self, entries):
        return app.api("rss-recover", dict(self.request, selection=entries))

    def test_preview_window_and_selection_are_read_only_until_confirmation(self):
        self.feed.return_value = self.xml(
            self.entry("a"), self.entry("a?src=rss"), self.entry("a?dup", "2026-12-19T08:00+09:00"),
            self.entry("saved"), self.entry("deleted"),
            self.entry("b", "2026-12-19T07:59+09:00", "Code"), self.entry("no", title="Other"),
            self.entry("unknown", "2026-12-19"), self.entry("late", "2026-12-19T08:00+09:00"),
            self.entry("early", "2026-12-18T07:59+09:00"))
        before = app.store("load", {})
        entries = self.preview()
        self.assertEqual([e["url"] for e in entries], [self.base + "b", self.base + "a"])
        self.assertEqual(before, app.store("load", {}))
        self.feed.assert_called_once_with("https://openai.com/news/rss.xml", feed=True)
        self.read.assert_not_called()
        self.summary.assert_not_called()
        result = self.recover(entries[1:])
        self.assertEqual((result["recovered"], result["skipped"]), (1, []))
        self.read.assert_called_once_with(self.base + "a", check_length=True, same_article=True)
        self.summary.assert_called_once()
        saved = app.store("load", {})
        item, old = saved["state"]["items"]
        self.assertEqual((item["url"], item["posted"], item["summary"], item["sources"]),
                         (self.base + "a", "2026-12-18T08:00:00+09:00", "要約", ["公式RSS"]))
        self.assertEqual([old], before["state"]["items"])
        for field in ("settings", "lastDaily", "dailyHistory", "runs", "removed"):
            self.assertEqual(saved["state"][field], before["state"][field])
        self.request["version"] = saved["version"]
        self.assertEqual(self.preview(), entries[:1])
        self.search.assert_not_called()

    def test_revalidation_rejects_changed_selection_before_any_body_read(self):
        rows = self.preview()
        for selection in ([], rows * 2, [rows[0], dict(rows[1], url="https://example.org")],
                          [dict(rows[0], site="note")], [dict(rows[0], title="changed")]):
            with self.assertRaises(ValueError):
                self.recover(selection)
        self.feed.return_value = self.xml(self.entry("a"))
        with self.assertRaisesRegex(ValueError, "候補"):
            self.recover(rows)
        snapshot = app.store("load", {})
        snapshot["state"]["settings"]["daily"]["officialRss"] = False
        app.store("save", snapshot)
        with self.assertRaisesRegex(ValueError, "保存内容"):
            self.recover(rows)
        self.read.assert_not_called()
        self.summary.assert_not_called()

    def test_incomplete_window_disabled_source_and_limit(self):
        for day in ("2026-12-20", "2026-02-30", "", None):
            with self.assertRaises(ValueError):
                app.api("rss-preview", dict(self.request, day=day))
        with self.assertRaisesRegex(ValueError, "10件"):
            self.recover([dict(site="OpenAI", key=str(i)) for i in range(11)])
        snapshot = app.store("load", {})
        snapshot["state"]["settings"]["daily"]["sites"] = ["note"]
        self.request.update(app.store("save", snapshot))
        with self.assertRaises(ValueError):
            self.preview()
        self.feed.assert_not_called()

    def test_failed_feed_and_body_limit_do_not_hide_other_results(self):
        snapshot = app.store("load", {})
        snapshot["state"]["settings"]["daily"]["sites"].append("Mistral AI")
        self.request.update(app.store("save", snapshot))
        self.feed.side_effect = [self.feed.return_value, ValueError("HTTP 503"), self.feed.return_value]
        result = app.api("rss-preview", self.request)
        self.assertEqual(result["errors"], {"Mistral AI": "HTTP 503"})
        self.read.side_effect = RateLimited("openai.com")
        outcome = self.recover(result["entries"])
        self.assertEqual(self.read.call_count, 1)
        self.assertEqual(outcome["recovered"], 0)
        self.assertEqual(len(outcome["skipped"]), 2)
        self.summary.assert_not_called()

    def test_exclusions_and_failed_summaries_do_not_save_or_change_retry_targets(self):
        before = app.store("load", {})
        rows = self.preview()
        self.read.side_effect = [dict(page("x"), url=rows[0]["url"], text="広告"),
                                 dict(page("y"), url=rows[1]["url"])]
        self.summary.side_effect = ValueError("失敗")
        result = self.recover(rows)
        self.assertEqual([e["reason"] for e in result["skipped"]], ["現在の除外語に該当", "本文取得後の要約に失敗"])
        self.summary.assert_called_once()
        self.assertEqual(app.store("load", {}), before)
