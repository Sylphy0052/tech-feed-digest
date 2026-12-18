"""Scheduled feed collection with a private database and no network calls."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch

import app
import collect
import periods


def article(name):
    url = "https://qiita.com/example/items/" + name
    return dict(key=collect.identify(url), url=url, title=name, text=name, fullText=True,
                posted="2026-01-01T12:00+09:00")


class FeedSummaries(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.replace(periods, "stamp", lambda: "2026-01-02 08:10")
        self.replace(app, "HOME", Path(home.name))
        self.replace(collect, "feed_pages", lambda *args, **kwargs: map(article, "abc"))
        self.replace(collect, "summarize", self.summarize)
        self.settings = dict(sites=["Qiita"], terms=[], exclude=[], publicTermsOnly=True,
                             feeds=[dict(kind="qiitaTags", name="python", limit=3)])
        state = dict(items=[], removed=[], settings=dict(daily=self.settings), runs=[])
        app.store("save", dict(version=0, state=state))
        self.sent = []

    def replace(self, module, name, value):
        replacement = patch.object(module, name, value)
        replacement.start()
        self.addCleanup(replacement.stop)

    def summarize(self, text, *, before_send=None):
        if before_send:
            before_send()
        self.sent.append(text)
        return dict(summary="summary " + text, tags=[])

    def fetch(self, scheduled=True):
        state = app.store("load", {})["state"]
        return app.collect_saved(state, self.settings, scheduled=scheduled)

    def test_reverse_completion_saves_immediately_and_preserves_feed_order(self):
        both_sent = Barrier(2, timeout=5)
        saved = Event()
        store = app.store

        def observe(command, payload):
            result = store(command, payload)
            if command == "checkpoint" and payload["entry"]["title"] == "b":
                saved.set()
            return result

        def reply(text, **kwargs):
            result = self.summarize(text, **kwargs)
            if text == "c":
                self.assertTrue(saved.is_set())
                return result
            both_sent.wait()
            if text == "a":
                self.assertTrue(saved.wait(5))
                with sqlite3.connect(app.HOME / "feed.sqlite") as db:
                    rows = db.execute("SELECT key FROM feed_pending").fetchall()
                self.assertEqual(rows, [(article("b")["key"],)])
                self.assertEqual(store("load", {})["version"], 1)
            return result

        self.replace(app, "store", observe)
        self.replace(collect, "summarize", reply)
        result = self.fetch()
        self.assertCountEqual(self.sent, "abc")
        self.assertEqual([(x["title"], x["summary"]) for x in result["items"]],
                         [("a", "summary a"), ("b", "summary b"), ("c", "summary c")])

    def test_limit_stops_waiting_send(self):
        self.check_waiting_send(storage_failure=False)

    def test_checkpoint_error_stops_waiting_send(self):
        self.check_waiting_send(storage_failure=True)

    def check_waiting_send(self, storage_failure):
        # Release the second CLI slot only after the collector signals a stop.
        stopped = Event()
        ready = Barrier(2, timeout=5)
        self.replace(collect, "Event", lambda: stopped)

        def reply(text, **kwargs):
            ready.wait()
            if text == "b":
                self.assertTrue(stopped.wait(5))
            result = self.summarize(text, **kwargs)
            if text == "a" and not storage_failure:
                raise collect.UsageLimitError("limit")
            return result

        self.replace(collect, "summarize", reply)
        if storage_failure:
            with sqlite3.connect(app.HOME / "feed.sqlite") as db:
                db.execute("CREATE TRIGGER full BEFORE INSERT ON feed_pending "
                           "BEGIN SELECT RAISE(ABORT, 'full'); END")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "full"):
                self.fetch()
        else:
            self.assertEqual(self.fetch()["stopReason"], "limit")
        self.assertEqual(self.sent, ["a"])

    def test_limit_waits_for_already_sent_article(self):
        sent = Barrier(2, timeout=5)
        stopped = Event()
        self.replace(collect, "Event", lambda: stopped)

        def reply(text, **kwargs):
            result = self.summarize(text, **kwargs)
            sent.wait()
            if text == "a":
                raise collect.UsageLimitError("limit")
            self.assertTrue(stopped.wait(5))
            return result

        self.replace(collect, "summarize", reply)
        result = self.fetch()
        self.assertEqual(result["stopReason"], "limit")
        self.assertCountEqual(self.sent, "ab")
        app.store("recover", {})
        items = {x["title"]: x for x in app.store("load", {})["state"]["items"]}
        self.assertEqual(set(items), {"a", "b"})
        self.assertTrue(items["a"]["summaryFailed"])
        self.assertEqual(items["b"]["summary"], "summary b")

    def test_deletion_while_waiting_skips_only_deleted_article(self):
        def reply(text, **kwargs):
            if text == "b":
                snapshot = app.store("load", {})
                snapshot["state"]["removed"].append(article("b")["key"])
                app.store("save", snapshot)
            return self.summarize(text, **kwargs)

        self.replace(collect, "summarize", reply)
        result = self.fetch()
        self.assertEqual(self.sent, ["a", "c"])
        self.assertEqual([x["title"] for x in result["items"]], ["a", "c"])

    def test_settings_changed_before_sending(self):
        changed = Event()

        def reply(text, **kwargs):
            if text == "a":
                snapshot = app.store("load", {})
                del snapshot["state"]["settings"]["daily"]
                app.store("save", snapshot)
                changed.set()
            self.assertTrue(changed.wait(5))
            return self.summarize(text, **kwargs)

        self.replace(collect, "summarize", reply)
        self.assertIsNone(self.fetch())
        self.assertEqual(self.sent, [])
        self.assertEqual(app.store("load", {})["state"]["items"], [])

    def test_individual_failure_does_not_stop_next_pair(self):
        def reply(text, **kwargs):
            result = self.summarize(text, **kwargs)
            if text == "a":
                raise ValueError("invalid summary")
            return result

        self.replace(collect, "summarize", reply)
        result = self.fetch()
        self.assertIsNone(result["stopReason"])
        self.assertCountEqual(self.sent, "abc")
        self.assertTrue(result["items"][0]["summaryFailed"])
        self.assertEqual(result["items"][2]["summary"], "summary c")

    def test_manual_feed_has_no_checkpoints(self):
        self.fetch(scheduled=False)
        self.assertEqual(self.sent, list("abc"))
        self.assertIsNone(app.store("recover", {}))
