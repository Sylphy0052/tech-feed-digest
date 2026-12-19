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
            dict(url=url("past"), posted="2026-12-02T08:00+09:00")])
        self.mock("backfill.preview", return_value=dict(page("past"), fullText=False))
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

    def test_past_article_failure_uses_publication_window_and_ignores_unsavable_urls(self):
        snapshot = self.load()
        settings = snapshot["state"]["settings"]["daily"]
        settings.update(expanded=True, backfill=True)
        app.store("save", snapshot)
        self.feed.side_effect = [dict(xml="<feed/>")]
        self.mock("feeds.qiita_items_page", return_value=[])
        self.mock("backfill.qiita_items_page", return_value=[
            dict(url=url(name), posted="2026-12-02T08:00+09:00") for name in ("past", "x" * 3001)])
        self.mock("backfill.preview", side_effect=ValueError("HTTP 503"))
        app.store("daily", app.collect_due(settings, "2026-12-19"))
        pending = self.load()["state"]["articleFailures"]
        self.assertEqual(len(pending), 4)
        self.assertEqual(pending[identify(url("past"))]["day"], "2026-12-02")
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
