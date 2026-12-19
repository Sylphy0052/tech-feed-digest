"""Digest lifecycle in an isolated feed database, with no external requests."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import app
import digests
from test_collect import article


TODAY = "2026-01-02"
DAY = "2026-01-01"
NAME = DAY + "/posted/public"


def page(title, posted=DAY + "T12:00+09:00"):
    return dict(article(title), posted=posted, date=TODAY, s="Qiita", summary="要約" + title,
                tags=[], history=[], saved=[], summaryFailed=False)


class DailyDigest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        mock = patch.object(app, "HOME", Path(home.name))
        mock.start()
        self.addCleanup(mock.stop)
        self.db = app.HOME / "feed.sqlite"
        self.daily = dict(sites=["Qiita"], terms=[], time="08:00")
        self.sent = []
        generate = patch("discovery.generate", self.generate)
        generate.start()
        self.addCleanup(generate.stop)
        self.hook = None
        self.state = dict(items=[], settings=dict(daily=self.daily), runs=[], removed=[])

    def generate(self, instruction, data, before_send):
        before_send()
        self.sent.append(data)
        if self.hook:
            self.hook()
        return dict(summary="統合" + str(len(self.sent)))

    def setup_feed(self, consent=digests.CONSENT):
        app.api("save", dict(state=self.state, version=0, digestConsent=consent))

    def edit(self, change=lambda state: None, **kwargs):
        snapshot = app.api("load", {})
        change(snapshot["state"])
        return app.api("save", dict(snapshot, **kwargs))

    def collect(self, pages, *, hourly=False, stop="", success=True):
        result = dict(items=pages, changes=[], message="取得", stamp=TODAY, stopReason=stop,
                      sites=dict(Qiita=dict(success=success, stamp=TODAY)))
        with patch("app.collect_saved", return_value=result), patch("app.due_settings", return_value=(self.daily, None)):
            app.store("daily", app.collect_due(self.daily, None if hourly else TODAY))

    def auto(self):
        name = digests.waiting(self.db, TODAY, restart=True)
        if name:
            digests.create(self.db, name, app.daily_digest)

    def manual(self, scope="public"):
        snapshot = app.api("load", {})
        keys = [x["key"] for x in snapshot["state"]["items"] if scope == "all" or x.get("publicSummary")]
        previous = snapshot["digests"]["records"].get(DAY+"/posted/"+scope, {}).get("id")
        return app.api("digest-create", dict(date=DAY, basis="posted", scope=scope, previous=previous,
                                              keys=keys, version=snapshot["version"]))

    def records(self):
        return app.api("digest-state", {})["records"]

    def test_qiita_api_refresh_preserves_posted_digest_without_summary_request(self):
        self.daily.update(feeds=[dict(kind="qiitaTags", name="python", limit=5)], expanded=True, exclude=[])
        self.setup_feed()
        original = page("one")
        self.collect([original])
        self.auto()
        before = self.records()[NAME]
        self.assertEqual(before["keys"], [original["key"]])
        row = dict(url=original["url"], title="one", text="api", created="2025-10-31T12:00+09:00",
                   updated="2026-01-02T10:00+09:00")
        request = dict(daily=self.daily, period=dict(first="2025-10-31", last=DAY, basis="posted"))
        with (patch("feeds.qiita_items_page", return_value=[row]),
              patch("feeds.preview", side_effect=[dict(xml="<feed/>"), dict(xml="<feed/>"),
                                                  dict(original, posted="")]) as read,
              patch("collect.summarize") as summarize):
            app.api("collect", request)
            self.assertEqual(read.call_count, 1)
            app.api("collect", dict(request, checkUpdates=True))
            read.assert_called_with(original["url"], check_length=True)
            summarize.assert_not_called()
        self.assertEqual(app.store("load", {})["state"]["items"][0]["posted"], original["posted"])
        self.assertEqual(self.records()[NAME], before)

    def test_default_off_and_old_client_save(self):
        self.setup_feed(None)
        self.collect([page("one")])
        self.auto()
        self.assertEqual(self.sent, [])
        self.manual()
        self.edit(digests={})
        self.assertFalse(app.api("digest-state", {})["enabled"])
        self.assertEqual(self.records()[NAME]["summary"], "統合1")
        self.edit(digestConsent=digests.CONSENT)
        self.edit()
        self.assertTrue(app.api("digest-state", {})["enabled"])
        self.edit(lambda state: state["settings"].pop("daily"))
        self.edit(lambda state: state["settings"].update(daily=self.daily))
        self.assertFalse(app.api("digest-state", {})["enabled"])

    def test_only_public_summaries_within_japan_calendar_day(self):
        self.state["items"] = [dict(page("取込"), publicSummary=True), page("旧記事")]
        self.setup_feed()
        self.collect([page("開始", "2025-12-31T15:00Z")], hourly=True)
        self.assertEqual(self.records(), {})
        self.collect([page("末尾", DAY+"T23:59+09:00"), page("翌日", TODAY+"T00:00+09:00"),
                      page("不明", ""), dict(page("失敗"), summaryFailed=True)])
        self.auto()
        self.auto()
        self.assertEqual(self.sent, [["要約末尾", "要約開始"]])
        self.assertEqual(self.records()[NAME]["excluded"], {"公開由来を確認できない": 2, "要約失敗": 1})
        self.assertEqual(app.api("load", {})["digests"]["records"][NAME]["summary"], "統合1")

    def test_import_and_recovery(self):
        self.setup_feed()
        self.collect([page("同じURL")], hourly=True)
        self.edit(lambda state: state["items"][0].update(text="取込", summary="非公開", publicSummary=True))
        version = app.store("version", {})["version"]
        app.store("checkpoint", dict(settings=self.daily, entry=page("復旧"), is_update=False,
                                     checked_version=version))
        app.store("recover", {})
        self.collect([])
        self.auto()
        self.assertEqual(self.sent, [["要約復旧"]])

    def test_interruption_precedes_partial_success(self):
        self.setup_feed()
        self.collect([page("記事")], stop="利用上限")
        self.auto()
        self.assertIn("利用上限", self.records()[NAME]["status"])
        self.assertFalse(self.sent)

    def test_no_input(self):
        self.setup_feed()
        self.collect([])
        self.auto()
        self.assertEqual(self.records()[NAME]["status"], "対象なし")
        self.assertEqual(self.sent, [])

    def test_manual_and_daily_reuse_only_identical_inputs(self):
        self.setup_feed()
        self.collect([page("A")], hourly=True)
        self.manual()
        self.collect([])
        self.auto()
        self.assertEqual(len(self.sent), 1)

    def test_additions_after_manual_creation_and_irrelevant_edits(self):
        self.setup_feed()
        self.collect([page("A")], hourly=True)
        self.manual()
        self.collect([page("B")])
        self.hook = lambda: self.edit(lambda state: state["items"][0].update(star=True))
        self.auto()
        self.assertEqual(self.sent[-1], ["要約B", "要約A"])
        self.assertEqual(self.records()[NAME]["summary"], "統合2")

    def test_cancel_between_batches(self):
        self.setup_feed()
        self.collect([page(str(i)) for i in range(11)])
        self.hook = lambda: self.edit(digestConsent=False)
        with self.assertRaises(ValueError):
            self.auto()
        self.auto()
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("summary", self.records()[NAME])

    def test_crash_after_start_does_not_retry(self):
        self.setup_feed()
        self.collect([page("a")])
        self.hook = lambda: (_ for _ in ()).throw(SystemExit())
        with self.assertRaises(SystemExit):
            self.auto()
        self.auto()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("中断", self.records()[NAME]["status"])

    def test_deletion_during_rebuild_and_failure_leave_no_stale_data(self):
        self.setup_feed()
        self.collect([page(str(i)) for i in range(11)])
        self.auto()
        self.assertEqual([len(group) for group in self.sent], [10, 1, 2])
        old = self.records()[NAME]
        self.hook = lambda: (_ for _ in ()).throw(ValueError("上限"))
        with self.assertRaises(ValueError):
            self.manual()
        self.assertEqual(self.records()[NAME]["summary"], "統合3")
        self.hook = lambda: app.api("digest-delete", dict(date=DAY, basis="posted", scope="public", id=old["id"]))
        with self.assertRaises(ValueError):
            self.manual()
        self.assertEqual(len(self.sent), 5)
        self.assertNotIn("summary", self.records()[NAME])
        self.assertEqual(len(app.store("load", {})["state"]["items"]), 11)

    def test_article_deletion_invalidates_every_scope(self):
        self.setup_feed()
        self.collect([page("A")])
        self.auto()
        self.manual("all")
        self.assertEqual(len(self.records()), 2)
        self.hook = lambda: self.edit(lambda state: state["items"].clear())
        with self.assertRaises(ValueError):
            self.manual()
        with sqlite3.connect(self.db) as db:
            raw, = db.execute("SELECT body FROM digests").fetchone()
        self.assertNotIn("統合", raw)
        self.assertNotIn(page("A")["key"], raw)

    def test_manual_failure_after_queue_does_not_trigger_another_send(self):
        self.setup_feed()
        self.collect([page("A")])
        self.hook = lambda: (_ for _ in ()).throw(ValueError("上限"))
        with self.assertRaises(ValueError):
            self.manual()
        self.hook = None
        self.auto()
        self.assertEqual(len(self.sent), 1)

    def test_all_sites_failed(self):
        self.setup_feed()
        self.collect([page("A")], success=False)
        self.auto()
        self.assertIn("全取得元で失敗", self.records()[NAME]["status"])
        self.assertEqual(self.sent, [])

    def test_waiting_is_revoked_even_after_opt_in_again(self):
        self.setup_feed()
        self.collect([page("A")])
        self.edit(digestConsent=False)
        self.edit(digestConsent=digests.CONSENT)
        self.auto()
        self.assertFalse(self.sent)

    def test_old_waiting_day_is_skipped(self):
        self.setup_feed()
        self.collect([page("A")])
        self.assertIsNone(digests.waiting(self.db, "2026-01-03", restart=True))
        self.assertFalse(self.sent)

    def test_unexpected_failure_can_be_retried_without_restart(self):
        self.setup_feed()
        self.collect([page("A")])
        self.hook = lambda: (_ for _ in ()).throw(RuntimeError("unexpected"))
        with self.assertRaises(RuntimeError):
            self.auto()
        self.hook = None
        self.manual()
        self.assertEqual(self.records()[NAME]["summary"], "統合2")

    def test_partial_versus_interrupted_site(self):
        self.setup_feed()
        result = dict(items=[page("A")], changes=[], message="取得", stamp=TODAY,
                      calendar=dict(first=TODAY, last=TODAY, clock="08:00", closed=TODAY, problems={"Zenn":"失敗"}),
                      sites=dict(Qiita=dict(success=True, stamp=TODAY),
                                 Zenn=dict(success=False, stamp=TODAY, outcome="取得失敗")))
        with patch("app.collect_saved", return_value=result):
            app.store("daily", app.collect_due(self.daily, TODAY))
        self.auto()
        self.assertEqual(self.sent, [["要約A"]])
        self.assertTrue(self.records()[NAME]["partial"])
        result["sites"]["Zenn"]["outcome"] = "中断"
        result["items"] = [page("B", TODAY+"T12:00+09:00")]
        with patch("app.collect_saved", return_value=result):
            app.store("daily", app.collect_due(self.daily, "2026-01-03"))
        self.assertIsNone(digests.waiting(self.db, "2026-01-03"))
        self.assertIn("中断", self.records()[TODAY+"/posted/public"]["status"])

    def test_real_worker_releases_lock_and_keeps_feed_available(self):
        from datetime import datetime
        from threading import Event
        self.setup_feed()
        self.collect([page("A")])
        started, finish = Event(), Event()

        def pause():
            started.set()
            self.assertTrue(finish.wait(5))

        self.hook = pause
        with patch("app.datetime") as clock:
            clock.now.return_value = datetime.fromisoformat(TODAY)
            app.start_digest(restart=True)
        try:
            self.assertTrue(started.wait(5))
            self.assertEqual(self.records()[NAME]["status"], "作成中")
            self.assertFalse(app.COLLECTION_LOCK.locked())
            with self.assertRaisesRegex(ValueError, "実行中"):
                self.manual()
        finally:
            finish.set()
            self.assertTrue(app.DIGEST_LOCK.acquire(timeout=5))
            app.DIGEST_LOCK.release()
        self.assertEqual(self.records()[NAME]["summary"], "統合1")

    def test_old_confirmation_cannot_restore_deleted_result(self):
        self.setup_feed()
        self.collect([page("A")])
        self.auto()
        record = self.records()[NAME]
        request = dict(date=DAY, basis="posted", scope="public", id=record["id"])
        version = app.store("version", {})["version"]
        app.api("digest-delete", request)
        with self.assertRaises(ValueError):
            app.api("digest-create", dict(request, previous=record["id"], version=version, keys=record["keys"]))
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("summary", self.records()[NAME])
