"""Recovery of interrupted scheduled feeds using a private SQLite database."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import app
import collect
from test_collect import article


def interrupted_feed():
    yield article("new")
    yield article("updated")
    # Interrupt the next read after the first pair has been summarized.
    raise InterruptedError("feed interrupted")


class FeedRecovery(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        replacement = patch.object(app, "HOME", Path(home.name))
        replacement.start()
        self.addCleanup(replacement.stop)
        self.db_path = app.HOME / "feed.sqlite"
        self.settings = dict(sites=["Qiita"], terms=[], exclude=[], publicTermsOnly=True,
                             expanded=True, time="00:00",
                             feeds=[dict(kind="qiitaTags", name="python", limit=3)])
        old = dict(article("updated"), text="old", summary="summary old", saved=[], tags=[])
        state = dict(items=[old], removed=[], settings=dict(daily=self.settings), runs=[])
        app.store("save", dict(version=0, state=state))
        self.before = app.store("load", {})
        self.sent = []
        with self.assertRaisesRegex(InterruptedError, "feed interrupted"):
            self.fetch(interrupted_feed())
        self.assertCountEqual(self.sent, ["new", "updated"])
        self.assertEqual(app.store("load", {}), self.before)
        self.assertCountEqual(self.pending(), [(article("new")["key"], 0),
                                               (article("updated")["key"], 1)])

    def fetch(self, pages):
        def summarize(text, *, before_send):
            before_send()
            self.sent.append(text)
            return dict(summary="summary " + text, tags=[])

        with patch.object(collect, "feed_pages", return_value=pages), \
                patch.object(collect, "summarize", summarize):
            return app.collect_due(self.settings, "2026-01-02")

    def pending(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute("SELECT key, is_update FROM feed_pending").fetchall()

    def assert_recovered(self):
        snapshot = app.store("load", {})
        state = snapshot["state"]
        self.assertEqual({k: v for k, v in state.items() if k != "items"},
                         dict(removed=[], settings=dict(daily=self.settings), runs=[]))
        self.assertCountEqual([(x["key"], x["text"], x["summary"]) for x in state["items"]],
                              [(article("new")["key"], "new", "summary new"),
                               (article("updated")["key"], "updated", "summary updated")])
        self.assertEqual(self.pending(), [])
        return snapshot

    def start_scheduler(self, waits=()):
        # Each simulated sleep allows another loop. No new collection is due.
        with patch.object(app, "due_settings", return_value=None), patch.object(app, "time") as clock:
            clock.sleep.side_effect = waits
            with self.assertRaises(StopIteration):
                app.schedule()

    def test_legacy_qiita_checkpoint_restores_work_without_draft_dates(self):
        snapshot = self.before
        snapshot["state"]["items"][0]["s"] = "Qiita"
        app.store("save", snapshot)
        with closing(sqlite3.connect(self.db_path)) as db:
            for key, body in db.execute("SELECT key, body FROM feed_pending").fetchall():
                entry = json.loads(body)
                entry.pop("checkpointVersion", None)
                entry["posted"] = "2025-10-31T12:00+09:00"
                db.execute("UPDATE feed_pending SET body=? WHERE key=?", (json.dumps(entry), key))
            db.commit()
        app.store("recover", {})
        state = self.assert_recovered()["state"]
        self.assertEqual({i["title"]: i["posted"] for i in state["items"]},
                         {"new": "", "updated": "2026-01-01T12:00+09:00"})

    def test_restart_then_reordered_feed_only_summarizes_unprocessed_article(self):
        self.start_scheduler()
        recovered = self.assert_recovered()
        app.store("recover", {})
        self.assertEqual(app.store("load", {}), recovered)

        self.sent.clear()
        result = self.fetch(map(article, ["updated", "unprocessed", "new"]))
        self.assertEqual(self.sent, ["unprocessed"])
        app.store("daily", result)
        state = app.store("load", {})["state"]
        self.assertCountEqual([x["title"] for x in state["items"]], ["new", "updated", "unprocessed"])
        self.assertEqual(state["lastDaily"], "2026-01-02")
        self.assertEqual(len(state["runs"]), 1)
        self.assertEqual(self.pending(), [])

    def test_removed_key_blocks_pending_addition(self):
        snapshot = app.store("load", {})
        snapshot["state"]["removed"].append(article("new")["key"])
        app.store("save", snapshot)
        self.assertEqual(self.pending(), [(article("updated")["key"], 1)])
        app.store("recover", {})
        state = app.store("load", {})["state"]
        self.assertEqual(state["removed"], [article("new")["key"]])
        self.assertEqual([x["text"] for x in state["items"]], ["updated"])

    def test_deletion_discards_pending_update_but_keeps_addition(self):
        snapshot = app.store("load", {})
        key = snapshot["state"]["items"].pop()["key"]
        snapshot["state"]["removed"].append(key)
        app.store("save", dict(snapshot, discard=[key]))
        self.assertEqual(self.pending(), [(article("new")["key"], 0)])
        app.store("recover", {})
        state = app.store("load", {})["state"]
        self.assertEqual(state["removed"], [key])
        self.assertEqual([x["text"] for x in state["items"]], ["new"])

    def test_daily_settings_change_discards_old_feed(self):
        snapshot = app.store("load", {})
        snapshot["state"]["settings"]["daily"]["feeds"][0]["name"] = "rust"
        app.store("save", snapshot)
        self.assertEqual(self.pending(), [])
        app.store("recover", {})
        self.assertEqual(app.store("load", {})["state"], snapshot["state"])

    def test_concurrent_summary_edit_wins_over_pending_update(self):
        snapshot = app.store("load", {})
        snapshot["state"]["items"][0]["summary"] = "edited"
        app.store("save", snapshot)
        app.store("recover", {})
        items = app.store("load", {})["state"]["items"]
        self.assertCountEqual([(x["text"], x["summary"]) for x in items],
                              [("old", "edited"), ("new", "summary new")])
        self.assertEqual(self.pending(), [])

    def test_failed_write_rolls_back_and_scheduler_retries(self):
        pending = self.pending()
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("CREATE TRIGGER full BEFORE INSERT ON feed "
                       "BEGIN SELECT RAISE(ABORT, 'full'); END")

        def wait_for_disk_space():
            self.assertEqual(app.store("load", {}), self.before)
            self.assertCountEqual(self.pending(), pending)
            with closing(sqlite3.connect(self.db_path)) as db:
                db.execute("DROP TRIGGER full")
            yield

        with patch("builtins.print") as report:
            self.start_scheduler(wait_for_disk_space())
        report.assert_called_once()
        self.assertIn("IntegrityError", report.call_args.args)
        self.assert_recovered()
