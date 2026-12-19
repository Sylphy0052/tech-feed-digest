"""Next collection shown in the status dialog and used by the scheduler."""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import app


def epoch(when):
    return datetime.fromisoformat(when + "+09:00").timestamp()


class Schedule(unittest.TestCase):
    def setUp(self):
        self.daily = dict(sites=["Qiita"], time="08:00", terms=[], expanded=True,
                          feeds=[dict(kind="qiitaTags", name="python", limit=3)])
        self.state = dict(settings=dict(daily=self.daily), items=[], runs=[])

    def check(self, now, expected, due=None):
        with patch.object(app, "store", return_value={"state": self.state}), \
                patch.object(app.time, "time", return_value=epoch(now)):
            self.assertEqual(app.next_collection(self.state, epoch(now)), expected)
            self.assertEqual(app.due_settings(), due)

    def test_earliest_time_and_daily_priority(self):
        for last, kind, at in [("06:45", "feed", "07:45"), ("07:00", "daily", "08:00"),
                               ("07:30", "daily", "08:00")]:
            with self.subTest(last=last):
                self.state["lastFeedCheck"] = epoch("2026-01-01 " + last)
                self.check("2026-01-01 07:31", dict(state="scheduled", kind=kind, at="2026-01-01 " + at))
        self.state["lastFeedCheck"] = epoch("2026-01-01 06:45")
        self.check("2026-01-01 07:44:59", dict(state="scheduled", kind="feed", at="2026-01-01 07:45"))
        self.check("2026-01-01 07:45", dict(state="waiting", kind="feed", at="2026-01-01 07:45"),
                   (self.daily, None))
        self.check("2026-01-01 08:00", dict(state="waiting", kind="daily", at="2026-01-01 08:00"),
                   (self.daily, "2026-01-01"))

    def test_note_tags_without_direct_feeds_follow_hourly_and_daily_priority(self):
        self.daily.update(sites=["note"], feeds=[], noteTags=[["Python"]])
        self.check("2026-01-01 07:45", dict(state="waiting", kind="feed", at=None), (self.daily, None))
        self.check("2026-01-01 08:00", dict(state="waiting", kind="daily", at="2026-01-01 08:00"),
                   (self.daily, "2026-01-01"))
        self.daily["expanded"] = False
        self.check("2026-01-01 07:45", dict(state="scheduled", kind="daily", at="2026-01-01 08:00"))
        self.daily.update(expanded=True, sites=["X"])
        self.check("2026-01-01 07:45", dict(state="paused"))

    def test_note_hourly_persists_only_new_items_and_does_not_search(self):
        self.daily.update(sites=["note"], feeds=[], noteTags=[["Python"]], publicTermsOnly=True,
                          terms=[["python"]], exclude=["omitted"])
        links = [f"https://note.com/dev/n/n{i:012d}" for i in range(6)]
        self.state.update(removed=[app.identify(links[0])],
                          items=[dict(url=links[1], key=app.identify(links[1]), excerpt=True)])
        entries = "".join(f"<item><link>{url}</link><pubDate>Thu, 01 Jan 2026 09:00:00 +0900</pubDate></item>"
                          for url in links)
        rss = dict(xml=f"<rss><channel>{entries}</channel></rss>")

        def article(url):
            text = "omitted" if url == links[2] else "article " + url[-1]
            return dict(url=url, title=text, text=text, fullText=True, posted="")

        with (tempfile.TemporaryDirectory() as home, patch.object(app, "HOME", Path(home)),
              patch("periods.stamp", return_value="2026-01-01 09:30"),
              patch("collect.search") as search, patch("collect.preview", return_value=rss) as feed,
              patch("collect.preview_note", side_effect=article) as read,
              patch("collect.summarize", return_value=dict(summary="done", tags=[])) as summarize):
            app.store("save", dict(version=0, state=self.state))
            for _ in range(2):
                state = app.store("load", {})["state"]
                result = app.collect_saved(state, self.daily, hourly=True, scheduled=True)
                app.store("daily", dict(settings=self.daily, result=result, hourly=True, today=None))
            saved = app.store("load", {})["state"]
        search.assert_not_called()
        self.assertEqual(feed.call_count, 2)
        self.assertEqual([c.args[0] for c in read.call_args_list], links[2:] + [links[2]])
        self.assertEqual(summarize.call_count, 3)
        self.assertEqual([i["url"] for i in saved["items"]], links[3:] + [links[1]])
        self.assertEqual([i["summary"] for i in saved["items"][:3]], ["done"] * 3)
        self.assertIn("削除済み1件", saved["runs"][0]["message"])
        self.assertIn("新着0件", saved["runs"][0]["message"])
        self.assertIn("lastFeedCheck", saved)
        self.assertNotIn("lastDaily", saved)

    def test_first_check_then_next_day_in_japan(self):
        self.check("2026-12-31 07:31", dict(state="waiting", kind="feed", at=None), (self.daily, None))
        self.state["lastDaily"] = "2026-12-31"
        self.state["lastFeedCheck"] = epoch("2026-12-31 23:30")
        self.check("2026-12-31 23:59", dict(state="scheduled", kind="feed", at="2027-01-01 00:30"))
        self.daily["expanded"] = False
        self.check("2026-12-31 23:59", dict(state="scheduled", kind="daily", at="2027-01-01 08:00"))
        self.check("2027-01-01 08:01", dict(state="waiting", kind="daily", at="2027-01-01 08:00"),
                   (self.daily, "2027-01-01"))

    def test_disabled_and_no_eligible_source(self):
        self.daily["sites"] = ["Zenn"]
        self.check("2026-01-01 08:01", dict(state="paused"))
        self.daily["terms"] = ["private", "public"]
        self.check("2026-01-01 08:01", dict(state="paused"))
        self.state["settings"]["include"] = ["public"]
        self.check("2026-01-01 08:01", dict(state="waiting", kind="daily", at="2026-01-01 08:00"),
                   (self.daily, "2026-01-01"))
        self.state["settings"].clear()
        self.check("2026-01-01 08:01", dict(state="disabled"))

    def test_poll_tracks_clock_lock_and_completed_run_without_writing(self):
        with tempfile.TemporaryDirectory() as home, patch.object(app, "HOME", Path(home)), \
                patch.object(app.time, "time") as clock:
            self.daily["expanded"] = False
            saved = app.store("save", dict(version=0, state=self.state))
            clock.return_value = epoch("2026-01-01 07:59")
            self.assertEqual(app.collection_status({}), dict(active=None))
            self.assertEqual(app.collection_status(saved)["schedule"]["state"], "scheduled")
            clock.return_value = epoch("2026-01-01 08:00")
            with app.COLLECTION_LOCK:
                self.assertEqual(app.collection_status(saved)["schedule"], dict(state="running"))
            self.assertEqual(app.collection_status(saved)["schedule"]["state"], "waiting")
            self.assertEqual(app.store("load", {}), dict(saved, state=self.state))
            self.state.update(lastDaily="2026-01-01", runs=[{"stamp": "2026-01-01 08:00"}])
            latest = app.store("save", dict(saved, state=self.state))
            status = app.collection_status(saved)
            self.assertEqual(status["version"], latest["version"])
            self.assertEqual(status["runs"], self.state["runs"])
            self.assertEqual(status["schedule"], dict(state="scheduled", kind="daily", at="2026-01-02 08:00"))
