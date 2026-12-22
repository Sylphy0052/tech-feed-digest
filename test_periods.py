"""Posting windows with isolated storage, simulated feeds and recorded outbound calls."""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import ANY, patch

import app
import library
from discovery import UsageLimitError
from periods import collection_period, posting_day, previous_collections


def url(name):
    return "https://qiita.com/example/items/" + name


def feed(rows):
    entries = "".join(f"<entry><link href='{url(name)}'/><title>{name}</title>"
                      f"<published>{posted}</published><updated>2026-12-19T06:00Z</updated></entry>"
                      for name, posted in rows.items())
    return "<feed>" + entries + "</feed>"


class PostingPeriods(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.replace("app.HOME", Path(home.name))
        self.clock = self.replace("periods.stamp", return_value="2026-12-19 08:10")
        self.replace("app.time.time", return_value=datetime(2026, 12, 19, 8, 10, tzinfo=app.JST).timestamp())
        self.rows = dict(early="2026-12-18T07:59:59+09:00", start="2026-12-17T23:00Z",
                         end="2026-12-19T07:59+09:00", next="2026-12-19T08:00+09:00",
                         naive="2026-12-18T19:00", missing="", day="2026-12-18")
        self.body = {}
        self.read = self.replace("feeds.preview", side_effect=self.preview)
        self.sent = []
        self.replace("collect.summarize", side_effect=self.summarize)
        self.settings = dict(sites=["Qiita"], feeds=[dict(kind="qiitaTags", name="python", limit=10)],
                             time="08:00", terms=[], exclude=[], expanded=True, publicTermsOnly=True)
        self.pages = self.replace("feeds.qiita_items_page", return_value=[])
        state = dict(items=[], removed=[], runs=[], settings=dict(daily=self.settings))
        app.store("save", dict(state=state, version=0))

    def replace(self, target, *args, **kwargs):
        patcher = patch(target, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def preview(self, link, **kwargs):
        if kwargs.get("feed"):
            return dict(xml=feed(self.rows))
        name = link.rsplit("/", 1)[1]
        return dict(url=link, title=name, fullText=True, text=self.body.get(name, name))

    def summarize(self, text, before_send):
        before_send()
        self.sent.append(text)
        return dict(summary="summary " + text, tags=[])

    def saved(self):
        return app.store("load", {})["state"]

    def test_daily_history_retains_30_runs_across_hourly_manual_and_browser_saves(self):
        self.rows = {}
        days = [f"2026-10-{day:02}" for day in range(1, 32)]
        for day in days:
            app.store("daily", app.collect_due(self.settings, day))
        self.assertIsNone(app.collect_due(self.settings, days[-1]))
        hourly = app.collect_saved(self.saved(), self.settings, hourly=True, scheduled=True)
        app.store("daily", dict(settings=self.settings, today=None, hourly=True, result=hourly))
        app.api("collect", dict(daily=self.settings))
        snapshot = app.store("load", {})
        snapshot["state"].pop("dailyHistory")
        app.store("save", snapshot)
        saved = self.saved()
        self.assertEqual([r["day"] for r in saved["dailyHistory"]], list(reversed(days[1:])))
        self.assertEqual(len(saved["runs"]), 30)
        self.assertTrue(saved["runs"][0]["message"].startswith("手動・定期条件"))
        self.assertTrue(saved["runs"][1]["message"].startswith("フィード新着確認"))
        self.assertEqual(self.sent, [])

    def test_daily_status_distinguishes_skips_failures_and_partial_summaries(self):
        snapshot = app.store("load", {})
        daily = snapshot["state"]["settings"]["daily"]
        daily["sites"].append("note")
        before = app.store("save", snapshot)
        self.replace("collect.summarize", side_effect=[ValueError("失敗"), dict(summary="成功", tags=[])])
        search = self.replace("collect.search", side_effect=[ValueError("接続失敗"), UsageLimitError("制限")])
        app.store("daily", app.collect_due(*app.due_settings()))
        status = app.collection_status(before)
        run, = status["dailyHistory"]
        self.assertEqual((run["day"], run["clock"]), ("2026-12-19", "08:00"))
        self.assertEqual(run["sites"]["note"], {"outcome": "検索語がないため未実行"})
        qiita = run["sites"]["Qiita"]
        self.assertNotIn("searchGroups", qiita)
        self.assertEqual((qiita["added"], qiita["summaries"], qiita["summaryFailures"]), (2, 2, 1))
        search.assert_not_called()
        snapshot = app.store("load", {})
        daily = snapshot["state"]["settings"]["daily"]
        daily.update(sites=["note", "OpenAI", "DeepSeek"], terms=["AI"], feeds=[])
        app.store("save", snapshot)
        app.store("daily", app.collect_due(daily, "2026-12-20"))
        latest, previous = self.saved()["dailyHistory"]
        self.assertEqual(previous, run)
        sites = latest["sites"]
        self.assertEqual((sites["note"]["outcome"], sites["note"]["failures"]), ("取得失敗", 1))
        self.assertEqual(sites["OpenAI"]["outcome"], "中断")
        self.assertEqual(sites["DeepSeek"], {"outcome": "中断のため未実行"})
        self.assertEqual([c.args[1] for c in search.call_args_list], ["note", "OpenAI"])

    def test_old_official_dates_do_not_add_or_remove_pending_candidates(self):
        snapshot = app.store("load", {})
        state = snapshot["state"]
        daily = state["settings"]["daily"]
        daily.update(sites=["Meta AI", "DeepSeek"], feeds=[], terms=["AI"])
        audio = "https://ai.meta.com/blog/audiobox/"
        voice = "https://ai.meta.com/blog/voicebox/"
        vision = "https://api-docs.deepseek.com/zh-cn/news/news260821/"
        dates = {audio: "2023-11-30", voice: "2023-06-16", vision: ""}
        pending = {app.identify(audio): dict(s="Meta AI", url=audio, title="previous", posted=dates[audio])}
        state["undated"] = pending
        app.store("save", snapshot)
        self.replace("collect.stamp", return_value="2026-12-20 08:08")
        self.replace("collect.search", side_effect=[[], [], [dict(url=audio), dict(url=voice)], [dict(url=vision)]])
        app.store("daily", app.collect_due(daily, "2026-12-19"))
        previous, = self.saved()["dailyHistory"]
        self.replace("collect.preview", side_effect=lambda link: dict(
            url=link, title="current", text="body", fullText=True, posted=dates[link]))
        app.store("daily", app.collect_due(daily, "2026-12-20"))
        saved = self.saved()
        sites = saved["dailyHistory"][0]["sites"]
        for site, count in [("Meta AI", 2), ("DeepSeek", 1)]:
            self.assertEqual(sites[site]["stats"].get("期間外"), count)
            self.assertEqual(sites[site]["unknown"], 0)
        self.assertEqual(saved["dailyHistory"][1:], [previous])
        self.assertEqual(saved["undated"], pending)
        self.assertEqual(saved["items"], [])
        self.assertEqual(self.sent, [])

    def test_date_only_must_overlap_the_window_even_at_extreme_offsets(self):
        # Dec 17 can last until Dec 18 21:00 JST. Dec 20 can start at Dec 19 19:00 JST.
        for clock, posted, outside in [("21:00", "2026-12-17", True), ("20:59", "2026-12-17", False),
                                       ("19:00", "2026-12-20", True), ("19:01", "2026-12-20", False)]:
            with self.subTest(clock=clock, posted=posted):
                period = collection_period(dict(daily=dict(time=clock)), daily="2026-12-19")
                self.assertEqual(period.excludes_date(posted), outside)

    def test_calendar_keeps_adjacent_dates_and_unresolved_times(self):
        self.rows = dict(old="2026-12-16", before="2026-12-17", after="2026-12-19", future="2026-12-20",
                         naive="2023-01-01T09:00", missing="", invalid="2026-02-30")
        app.api("collect", dict(daily=self.settings, period=dict(first="2026-12-18", last="2026-12-18",
                                                               basis="posted")))
        saved = self.saved()
        self.assertCountEqual([x["title"] for x in saved["undated"].values()],
                              ["before", "after", "naive", "missing", "invalid"])
        self.assertIn("期間外2件", saved["runs"][0]["message"])
        self.assertEqual(saved["collectionHistory"][0]["observed"], [])
        self.assertEqual(saved["items"], [])
        self.assertEqual(self.sent, [])

    def test_article_time_can_correct_an_old_feed_date_before_filtering(self):
        self.rows = dict(corrected="2023-11-30")
        self.read.side_effect = lambda link, **kw: (self.preview(link, **kw) if kw.get("feed") else
                                                  dict(self.preview(link), posted="2026-12-18T08:00+09:00"))
        app.store("daily", app.collect_due(*app.due_settings()))
        saved = self.saved()
        self.assertEqual([x["title"] for x in saved["items"]], ["corrected"])
        self.assertEqual(self.sent, ["corrected"])
        self.assertNotIn("期間外", saved["dailyHistory"][0]["sites"]["Qiita"]["stats"])

    def test_hourly_zenn_date_only_can_overlap_just_the_lookback(self):
        daily = self.zenn_settings(["python"])
        rows = dict(near="2026-12-17", far="2026-12-16")
        self.read.side_effect = lambda link, **kw: self.zenn_feed(rows) if kw.get("feed") else self.preview(link)
        result = app.collect_saved(self.saved(), daily, hourly=True, scheduled=True)
        self.assertEqual([x["title"] for x in result["undated"].values()], ["near"])
        self.assertEqual(result["metrics"]["Zenn"]["unknown"], 1)
        self.assertEqual(self.sent, [])

    def test_late_daily_and_next_hourly_partition_the_boundary(self):
        due = app.due_settings()
        self.assertEqual(due, (self.settings, "2026-12-19"))
        app.store("daily", app.collect_due(*due))
        self.assertCountEqual(self.sent, ["start", "end"])
        saved = self.saved()
        self.assertCountEqual([x["title"] for x in saved["items"]], ["start", "end"])
        self.assertCountEqual([x["title"] for x in saved["undated"].values()], ["day", "naive", "missing"])
        self.assertIn("2026-12-18 08:00", saved["runs"][0]["message"])
        self.assertNotIn("text", next(iter(saved["undated"].values())))
        self.sent.clear()
        result = app.collect_saved(saved, self.settings, hourly=True, scheduled=True)
        self.assertEqual(self.sent, ["next"])
        self.assertEqual(result["items"][0]["title"], "next")

    def zenn_settings(self, topics, *, clock="08:00", limit=10):
        snapshot = app.store("load", {})
        daily = snapshot["state"]["settings"]["daily"]
        daily.update(sites=["Zenn"], time=clock, feeds=[
            dict(kind="zennTopics", name=name, limit=limit) for name in topics])
        app.store("save", snapshot)
        return daily

    def zenn_feed(self, rows):
        return dict(xml=feed(rows).replace("qiita.com/example/items/", "zenn.dev/dev/articles/"))

    def test_hourly_zenn_catches_late_posts_once_and_preserves_daily_history(self):
        daily = self.zenn_settings(["python", "codex"])
        self.read.side_effect = lambda link, **kw: self.zenn_feed({}) if kw.get("feed") else self.preview(link)
        app.store("daily", app.collect_due(daily, "2026-12-19"))
        before = self.saved()
        self.clock.return_value = "2026-12-20 06:30"
        rows = dict(too_old="2026-12-18T19:59:59+09:00", start="2026-12-18T11:00:00Z",
                    late="2026-12-19T07:59:59+09:00", current="2026-12-19T08:00:00+09:00")
        self.read.side_effect = lambda link, **kw: self.zenn_feed(rows) if kw.get("feed") else self.preview(link)
        self.read.reset_mock()
        for _ in range(2):
            result = app.collect_saved(self.saved(), daily, hourly=True, scheduled=True)
            app.store("daily", dict(settings=daily, result=result, today=None, hourly=True))
        saved = self.saved()
        self.assertEqual([x["title"] for x in saved["items"]], ["current", "start", "late"])
        self.assertCountEqual(self.sent, ["current", "start", "late"])
        self.assertEqual(self.read.call_count, 7)  # Four feeds and three article pages.
        self.assertEqual(saved["items"][1]["posted"], "2026-12-18T20:00:00+09:00")
        self.assertEqual(len(saved["items"][1]["sources"]), 2)
        self.assertIn("期間開始前12時間の補完2件", saved["runs"][1]["message"])
        self.assertIn("補完0件", saved["runs"][0]["message"])
        for field in ("lastDaily", "dailyHistory", "collectionHistory"):
            self.assertEqual(saved[field], before[field])

    def test_zenn_uses_remaining_feed_slots_and_reads_current_posts_first(self):
        daily = self.zenn_settings(["python", "codex"], limit=2)
        late = "2026-12-19T07:00+09:00"
        current = "2026-12-19T08:00+09:00"

        def read(link, **kw):
            if not kw.get("feed"):
                return self.preview(link)
            if "/python/" in link:
                return self.zenn_feed(dict(older=late, extra=late, first=current))
            return self.zenn_feed(dict(first=late, second=current, third=current))

        self.read.side_effect = read
        result = app.collect_saved(self.saved(), daily, hourly=True, scheduled=True)
        self.assertEqual([c.args[0].split("/")[-1] for c in self.read.call_args_list[2:]],
                         ["first", "second", "third", "older"])
        self.assertEqual([x["title"] for x in result["items"]], ["first", "second", "third", "older"])
        self.assertIn("補完1件", result["message"])

    def test_zenn_late_copy_cannot_override_current_post_or_expand_qiita(self):
        daily = self.zenn_settings(["a", "b"])
        snapshot = app.store("load", {})
        daily["sites"].append("Qiita")
        daily["feeds"].extend(self.settings["feeds"])
        snapshot["state"]["settings"]["daily"] = daily
        app.store("save", snapshot)
        current = "2026-12-19T08:01+09:00"
        late = "2026-12-19T07:59:59+09:00"

        def read(link, **kw):
            if not kw.get("feed"):
                return self.preview(link)
            if "qiita.com" in link:
                return dict(xml=feed(dict(skipped=late)))
            if "/a/" in link:
                return self.zenn_feed(dict(one=current, two=late))
            return self.zenn_feed(dict(one=late, two=current))

        self.read.side_effect = read
        result = app.collect_saved(self.saved(), daily, hourly=True, scheduled=True)
        self.assertCountEqual(self.sent, ["one", "two"])
        self.assertEqual([x["posted"] for x in result["items"]], [current, current])
        self.assertIn("補完0件", result["message"])
        self.assertEqual(self.read.call_count, 5)

    def test_zenn_rechecks_body_time_and_respects_removals_and_exclusions(self):
        daily = self.zenn_settings(["python"], clock="07:45")
        snapshot = app.store("load", {})
        daily["exclude"] = ["hidden"]
        snapshot["state"]["settings"]["daily"] = daily
        snapshot["state"]["removed"].append(app.identify("https://zenn.dev/dev/articles/deleted"))
        app.store("save", snapshot)
        rows = dict(deleted="2026-12-19T07:30+09:00", hidden="2026-12-19T07:30+09:00",
                    unknown="", recovered="", corrected="2026-12-19T07:00+09:00")
        times = dict(recovered="2026-12-18T19:45:00+09:00", corrected="2026-12-18T19:44:59+09:00")

        def read(link, **kw):
            if kw.get("feed"):
                return self.zenn_feed(rows)
            page = self.preview(link)
            return dict(page, posted=times.get(page["title"], ""))

        self.read.side_effect = read
        result = app.collect_saved(self.saved(), daily, hourly=True, scheduled=True)
        self.assertEqual(self.sent, ["recovered"])
        self.assertEqual([x["title"] for x in result["undated"].values()], ["unknown"])
        self.assertEqual(self.read.call_count, 5)
        self.assertIn("補完1件", result["message"])

    def test_zenn_manual_and_daily_do_not_extend_the_start_of_the_window(self):
        daily = self.zenn_settings(["python"])
        self.read.return_value = self.zenn_feed(dict(old="2026-12-18T07:59:59+09:00"))
        self.read.side_effect = None
        app.api("collect", dict(daily=daily))
        app.store("daily", app.collect_due(daily, "2026-12-19"))
        self.assertEqual(self.read.call_count, 2)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.saved()["items"], [])

    def test_resolved_candidates_do_not_linger_after_import_or_deletion(self):
        app.store("daily", app.collect_due(*app.due_settings()))
        snapshot = app.store("load", {})
        state = snapshot["state"]
        keys = {row["title"]: key for key, row in state["undated"].items()}
        state["items"].append(dict(key=keys["day"], url=url("day")))
        state["removed"].append(keys["naive"])
        app.store("save", snapshot)
        self.assertEqual(list(self.saved()["undated"]), [keys["missing"]])

    def test_hourly_then_daily_and_manual_preserve_first_fetch_and_history(self):
        self.clock.return_value = "2026-12-18 18:30"
        self.rows = {"start": self.rows["start"]}
        result = app.collect_saved(self.saved(), self.settings, hourly=True, scheduled=True)
        app.store("daily", dict(settings=self.settings, today=None, hourly=True, result=result))
        snapshot = app.store("load", {})
        snapshot["state"]["items"][0].update(star=True, history=[dict(question="Q")], date="2026-12-18")
        app.store("save", snapshot)
        self.clock.return_value = "2026-12-19 08:10"
        app.store("daily", app.collect_due(*app.due_settings()))
        self.assertEqual(self.sent, ["start"])
        self.body["start"] = "updated"
        result = app.api("collect", dict(daily=self.settings, checkUpdates=True,
                                         period=dict(first="2026-12-18", last="2026-12-19")))
        self.assertEqual((result["added"], result["updated"]), (0, 1))
        item, = self.saved()["items"]
        self.assertTrue(item["star"])
        self.assertEqual(item["history"], [dict(question="Q")])
        self.assertEqual(item["date"], "2026-12-18")
        self.assertEqual(item["summary"], "summary updated")
        self.assertEqual(self.sent, ["start", "updated"])

    def test_saved_body_is_skipped_before_connection_and_manual_check_is_one_shot(self):
        self.rows = dict(start=self.rows["start"])
        app.api("collect", dict(daily=self.settings))
        self.read.reset_mock()
        self.body["start"] = "revised"
        app.store("daily", app.collect_due(*app.due_settings()))
        self.assertEqual([call.args[0] for call in self.read.call_args_list],
                         ["https://qiita.com/tags/python/feed"])
        saved = self.saved()
        self.assertIn("本文取得を省略1件", saved["runs"][0]["message"])
        self.assertIn("取得0件", saved["runs"][0]["message"])
        self.assertEqual(saved["items"][0]["text"], "start")
        self.assertEqual(self.sent, ["start"])
        for check in (True, True, False, "true"):
            self.read.reset_mock()
            app.api("collect", dict(daily=self.settings, checkUpdates=check))
            bodies = [c.args[0] for c in self.read.call_args_list if not c.kwargs.get("feed")]
            self.assertEqual(bodies, [url("start")] if check is True else [])
        self.assertEqual(self.sent, ["start", "revised"])
        self.assertEqual(self.saved()["items"][0]["text"], "revised")
        self.assertNotIn("checkUpdates", self.saved()["settings"]["daily"])

    def test_skip_preserves_new_feed_labels_but_respects_exclusions(self):
        self.rows = dict(start=self.rows["start"])
        app.api("collect", dict(daily=self.settings))
        snapshot = app.store("load", {})
        saved = snapshot["state"]
        article, = saved["items"]
        article.update(star=True, history=[dict(question="Q")], posted="2026-12-18")
        settings = saved["settings"]["daily"]
        settings["feeds"].append(dict(kind="qiitaTags", name="AI", limit=10))
        settings["exclude"] = ["start"]
        app.store("save", snapshot)
        self.read.reset_mock()
        app.api("collect", dict(daily=settings))
        self.assertEqual(self.saved()["items"], [article])
        snapshot = app.store("load", {})
        settings = snapshot["state"]["settings"]["daily"]
        settings["exclude"] = []
        app.store("save", snapshot)
        app.api("collect", dict(daily=settings))
        self.assertTrue(all(c.kwargs.get("feed") for c in self.read.call_args_list))
        updated, = self.saved()["items"]
        self.assertEqual(updated["sources"], ["Qiita タグ「python」", "Qiita タグ「AI」"])
        self.assertEqual(updated["posted"], "2026-12-18T08:00+09:00")
        for field in ("date", "time", "star", "history", "summary", "text"):
            self.assertEqual(updated[field], article[field])

    def test_api_supplement_skips_same_qiita_id_under_different_author(self):
        self.rows = dict(start=self.rows["start"])
        app.api("collect", dict(daily=self.settings))
        self.rows = {}
        self.pages.return_value = [dict(url="https://qiita.com/other/items/start?utm_source=tag",
                                        title="start", text="excerpt", created="2026-10-31T09:00+09:00")]
        self.read.reset_mock()
        app.api("collect", dict(daily=self.settings))
        self.assertEqual(self.read.call_count, 1)
        self.assertTrue(self.read.call_args.kwargs["feed"])
        self.assertEqual(len(self.saved()["items"]), 1)
        self.assertEqual(self.sent, ["start"])

    def test_public_search_skips_known_localized_url_and_reads_only_new_article(self):
        snapshot = app.store("load", {})
        prefs = snapshot["state"]["settings"]
        prefs.update(sites=["OpenAI"], feeds=[], exclude=[])
        app.store("save", snapshot)
        existing = "https://openai.com/ja-JP/index/example/"
        fresh = "https://openai.com/index/other/"
        search = self.replace("collect.search", return_value=[dict(url=existing)])
        read = self.replace("collect.preview", side_effect=lambda link: dict(
            url=link, title="title", fullText=True, text=link, posted="2026-12-19T06:00+09:00"))
        request = dict(current=prefs, terms=["AI"])
        app.api("collect", request)
        search.return_value = [dict(url="https://www.openai.com/index/example?utm_source=tag"), dict(url=fresh)]
        read.reset_mock()
        app.api("collect", request)
        read.assert_called_once_with(fresh)
        self.assertEqual(self.sent, [existing, fresh])
        self.assertEqual(len(self.saved()["items"]), 2)
        self.assertIn("本文取得を省略1件", self.saved()["runs"][0]["message"])

    def test_excerpt_and_missing_text_still_fetch_bodies(self):
        self.rows = dict(start=self.rows["start"], end=self.rows["end"])
        app.api("collect", dict(daily=self.settings))
        snapshot = app.store("load", {})
        first, second = snapshot["state"]["items"]
        first.update(excerpt=True, fullText=False, text="excerpt")
        second.update(text="")
        app.store("save", snapshot)
        self.read.reset_mock()
        self.sent.clear()
        app.api("collect", dict(daily=self.settings))
        self.assertCountEqual([c.args[0] for c in self.read.call_args_list if not c.kwargs.get("feed")],
                              [url("start"), url("end")])
        self.assertCountEqual(self.sent, ["start", "end"])
        self.assertTrue(all(row["fullText"] and not row["excerpt"] for row in self.saved()["items"]))

    def test_zenn_retry_then_skip_and_never_revisit_deleted_article(self):
        snapshot = app.store("load", {})
        settings = snapshot["state"]["settings"]["daily"]
        settings.update(sites=["Zenn"], feeds=[dict(kind="zennTopics", name="python", limit=10)])
        app.store("save", snapshot)
        link = "https://zenn.dev/example/articles/start"
        xml = feed(dict(start=self.rows["start"])).replace(url("start"), link)
        body = dict(url=link, title="start", text="saved", fullText=True)
        self.read.side_effect = [dict(xml=xml), body, dict(xml=xml), ValueError("HTTP 503"),
                                 dict(xml=xml), body, dict(xml=xml), dict(xml=xml)]
        app.api("collect", dict(daily=settings))
        app.api("collect", dict(daily=settings, checkUpdates=True))
        self.assertTrue(self.saved()["articleFailures"])
        app.api("collect", dict(daily=settings))
        self.assertFalse(self.saved()["articleFailures"])
        app.api("collect", dict(daily=settings))
        snapshot = app.store("load", {})
        snapshot["state"]["removed"].append(snapshot["state"]["items"].pop()["key"])
        app.store("save", snapshot)
        app.api("collect", dict(daily=settings, checkUpdates=True))
        self.assertEqual(self.saved()["items"], [])
        self.assertEqual(self.sent, ["saved"])
        self.assertEqual([c.args[0] for c in self.read.call_args_list if not c.kwargs.get("feed")], [link] * 3)

    def test_earlier_month_pages_past_newer_posts_and_keeps_partial_results(self):
        first_page = [dict(url=url(str(i)), title=str(i), text="text", created=self.rows["next"]) for i in range(100)]
        # One draft created before the period cannot rule out later pages.
        first_page[0].update(created="2026-10-31T12:00Z", updated=self.rows["next"])
        dates = {"0": self.rows["next"], "past": "2026-11-18T23:00Z"}

        def preview(link, **kwargs):
            page = self.preview(link, **kwargs)
            if not kwargs.get("feed"):
                page["posted"] = dates.get(link.split("/")[-1], "")
            return page

        self.read.side_effect = preview
        self.pages.side_effect = [first_page, [dict(url=url("past"), title="past", text="text",
                                                    created="2026-11-18T23:00Z")]]
        self.rows = {}
        request = dict(daily=self.settings, period=dict(first="2026-11-20", last="2026-12-18"))
        app.api("collect", request)
        self.assertEqual(self.sent, ["past"])
        self.assertEqual(self.pages.call_count, 2)
        self.assertIn("未確認の日 2026-11-21〜2026-12-18", self.saved()["runs"][0]["message"])
        self.assertIn("過去記事 追加1件", self.saved()["runs"][0]["message"])
        self.pages.side_effect = ValueError("配信エラー")
        self.rows["other"] = "2026-12-04T12:00+09:00"
        app.api("collect", request)
        self.assertEqual(self.sent, ["past", "other"])
        site = self.saved()["siteStatus"]["Qiita"]
        self.assertFalse(site["success"])
        self.assertIn("未確認", site["details"])
        self.assertIn("配信エラー", site["errors"])

    def test_public_results_are_checked_locally_even_when_search_ignores_dates(self):
        snapshot = app.store("load", {})
        settings = snapshot["state"]["settings"]["daily"]
        settings.update(feeds=[], terms=["Python"])
        app.store("save", snapshot)
        hits = [dict(url=url(k)) for k in self.rows]
        search = self.replace("collect.search", return_value=hits)

        def preview(link):
            name = link.split("/")[-1]
            return dict(self.preview(link), posted=self.rows[name])

        self.replace("collect.preview", side_effect=preview)
        app.api("collect", dict(daily=settings, period=dict(first="2026-12-18", last="2026-12-19")))
        search.assert_called_once_with("Python after:2026-12-16 before:2026-12-20", "Qiita", stats=ANY)
        self.assertCountEqual(self.sent, ["early", "start", "end"])
        self.assertIn("通常取得 追加2件・過去記事 追加1件", self.saved()["runs"][0]["message"])
        self.assertEqual(len(self.saved()["undated"]), 3)

    def test_daily_search_counts_before_merging_rows_and_applying_the_site_limit(self):
        snapshot = app.store("load", {})
        daily = snapshot["state"]["settings"]["daily"]
        daily.update(sites=["note"], feeds=[], terms=[["python"], ["tts"], ["video"]], expanded=False)
        app.store("save", snapshot)
        links = [f"https://note.com/dev/n/n{i:012d}" for i in range(11)]
        replies = iter([links + [links[0], "https://example.com/other"], [links[0]], []])

        def search(prompt, *, search_term, search_domains, **kwargs):
            call = dict(type="tool_use", id="first", name="WebSearch", input=dict(query=search_term, allowed_domains=search_domains))
            hits = [dict(url=link, title="result") for link in next(replies)]
            result = dict(type="tool_result", tool_use_id="first", content="Links: " + json.dumps(hits))
            return [dict(type="assistant", message=dict(content=[call])),
                    dict(type="user", message=dict(content=[result]))]

        ask = self.replace("discovery.ask", side_effect=search)
        read = self.replace("collect.preview", side_effect=lambda link, **kw:
                            dict(self.preview(link), posted="2026-12-19T06:00+09:00"))
        self.replace("collect.stamp", return_value="2026-12-19 08:10")
        app.store("daily", app.collect_due(*app.due_settings()))
        record = self.saved()["dailyHistory"][0]["sites"]["note"]
        self.assertEqual(record["searchGroups"], [dict(candidates=13, selected=10),
                                                  dict(candidates=1, selected=1),
                                                  dict(candidates=0, selected=0)])
        self.assertEqual((record["stats"]["検索候補"], record["stats"]["検索上限"]), (14, 1))
        self.assertEqual((ask.call_count, read.call_count, record["added"]), (3, 10, 2))
        self.assertEqual(len(self.sent), 2)

    def test_daily_search_keeps_missing_rows_distinct_from_empty_results(self):
        snapshot = app.store("load", {})
        daily = snapshot["state"]["settings"]["daily"]
        daily.update(sites=["note"], feeds=[], terms=[["a" * 351], ["tts"], ["video"]])
        app.store("save", snapshot)
        search = self.replace("collect.search", side_effect=[ValueError("検索失敗"), []])
        app.store("daily", app.collect_due(*app.due_settings()))
        record = self.saved()["dailyHistory"][0]["sites"]["note"]
        self.assertEqual(record["searchGroups"], [None, None, dict(candidates=0, selected=0)])
        self.assertEqual([c.args[0] for c in search.call_args_list], ["tts", "video"])

    def test_daily_search_keeps_completed_counts_on_usage_limit(self):
        snapshot = app.store("load", {})
        daily = snapshot["state"]["settings"]["daily"]
        daily.update(sites=["note"], feeds=[], terms=[["python"], ["tts"], ["video"]])
        app.store("save", snapshot)
        search = self.replace("collect.search", side_effect=[[], UsageLimitError("利用制限")])
        app.store("daily", app.collect_due(*app.due_settings()))
        record = self.saved()["dailyHistory"][0]["sites"]["note"]
        self.assertEqual(record["searchGroups"], [dict(candidates=0, selected=0), None, None])
        self.assertEqual(search.call_count, 2)

    def test_daily_groups_share_site_limit_and_keep_newest_per_group(self):
        snapshot = app.store("load", {})
        settings = snapshot["state"]["settings"]["daily"]
        settings.update(sites=["OpenAI"], feeds=[], terms=[["python", "codex"], ["tts"], ["video"]],
                        expanded=False)
        app.store("save", snapshot)
        base = "https://openai.com/index/"
        search = self.replace("collect.search", side_effect=[
            [dict(url=base + name) for name in ("old", "new")],
            [dict(url=base + "old?utm_source=feed"), dict(url=base + "voice")],
            [dict(url=base + "video")]])
        self.replace("collect.stamp", return_value="2026-12-19 08:10")

        def preview(link):
            hour = {"new": 7, "old": 6, "voice": 1, "video": 0}[link.split("/")[-1]]
            return dict(self.preview(link), posted=f"2026-12-19T0{hour}:00+09:00")

        read = self.replace("collect.preview", side_effect=preview)
        app.store("daily", app.collect_due(*app.due_settings()))
        self.assertEqual([c.args for c in search.call_args_list],
                         [("python OR codex", "OpenAI"), ("tts", "OpenAI"), ("video", "OpenAI")])
        self.assertEqual(read.call_count, 4)
        self.assertEqual(self.sent, ["new", "voice"])
        self.assertCountEqual([i["title"] for i in self.saved()["items"]], ["new", "voice"])
        app.collect_saved(self.saved(), settings, hourly=True, scheduled=True)
        self.assertEqual(search.call_count, 3)

    def test_daily_rss_persists_article_and_counts_without_hourly_or_repeat_reads(self):
        snapshot = app.store("load", {})
        settings = snapshot["state"]["settings"]["daily"]
        settings.update(sites=["OpenAI"], feeds=[], officialRss=True, terms=[["codex"], ["tts"]])
        app.store("save", snapshot)
        link = "https://openai.com/index/demo"
        xml = (f"<rss><channel><item><title>Codex</title><link>{link}</link>"
               "<pubDate>Fri, 18 Dec 2026 11:30:00 GMT</pubDate></item></channel></rss>")
        self.replace("collect.stamp", return_value="2026-12-19 08:10")
        self.replace("collect.search", return_value=[])
        read = self.replace("collect.preview", side_effect=[dict(xml=xml),
                            dict(self.preview(link), posted="2026-12-18"), dict(xml=xml)])
        app.store("daily", app.collect_due(*app.due_settings()))
        saved = self.saved()
        item, = saved["items"]
        self.assertEqual((item["url"], item["posted"]), (link, "2026-12-18T20:30:00+09:00"))
        self.assertIn("RSS候補1件", saved["siteStatus"]["OpenAI"]["details"])
        self.assertIn("RSS候補1件", saved["runs"][0]["message"])
        self.assertEqual(saved["dailyHistory"][0]["sites"]["OpenAI"]["stats"]["RSS候補"], 1)
        self.assertEqual(saved["dailyHistory"][0]["sites"]["OpenAI"]["searchGroups"],
                         [dict(candidates=0, selected=0), dict(candidates=0, selected=0)])
        self.assertEqual(saved["dailyHistory"][0]["sites"]["OpenAI"]["rssCheck"], {"total": 1, "missing": 0})
        app.collect_saved(saved, settings, hourly=True, scheduled=True)
        self.assertEqual(read.call_count, 2)
        app.api("collect", dict(daily=settings))
        self.assertEqual(read.call_count, 3)
        read.assert_called_with("https://openai.com/news/rss.xml", feed=True)
        self.assertEqual(self.sent, ["demo"])
        self.assertEqual(len(self.saved()["items"]), 1)

    def test_daily_rss_counts_distinct_matches_and_keeps_snapshot_after_recovery(self):
        base = "https://openai.com/index/"
        snapshot = app.store("load", {})
        state = snapshot["state"]
        daily = state["settings"]["daily"]
        daily.update(sites=["OpenAI"], feeds=[], terms=[["codex"], ["voice"]], officialRss=True)
        state["removed"].append(app.identify(base + "removed"))
        state["items"].append(dict(self.preview(base + "saved"), key=app.identify(base + "saved")))
        app.store("save", snapshot)

        def entry(slug, time="start", title="Codex"):
            return (f"<item><link>{base}{slug}</link><title>{title}</title>"
                    f"<pubDate>{self.rows[time]}</pubDate></item>")

        rows = [entry("saved"), entry("web"), entry("new", "end", "Voice"), entry("missing"),
                entry("new?src=rss"), entry("removed"), entry("early", "early"), entry("next", "next"),
                entry("unknown", "day"), entry("other", title="Other")]
        xml = "<rss><channel>" + "".join(rows) + "</channel></rss>"

        def read(link, **kwargs):
            if kwargs.get("feed"):
                return dict(xml=xml)
            if link == base + "missing":
                raise ValueError("HTTP 503")
            return self.preview(link)

        self.replace("collect.stamp", return_value="2026-12-19 08:10")
        self.replace("retry_articles.stamp", return_value="2026-12-19 08:10")
        self.replace("collect.search", side_effect=[[dict(url=base + "web", title="Codex")], []])
        fetch = self.replace("collect.preview", side_effect=read)
        version = app.store("daily", app.collect_due(*app.due_settings()))
        saved = self.saved()
        record = saved["dailyHistory"][0]["sites"]["OpenAI"]
        self.assertEqual(record["rssCheck"], {"total": 4, "missing": 1})
        self.assertNotIn(base, str(record))
        self.assertCountEqual([item["url"] for item in saved["items"]], [base + s for s in ("saved", "web", "new")])
        self.assertCountEqual(self.sent, ["web", "new"])
        self.assertEqual([c.args[0] for c in fetch.call_args_list if c.kwargs.get("feed")],
                         ["https://openai.com/news/rss.xml"])

        request = dict(version, day="2026-12-19")
        selection = app.api("rss-preview", request)["entries"]
        self.assertEqual([e["url"] for e in selection], [base + "missing"])
        self.replace("retry_articles.preview", side_effect=self.preview)
        self.replace("retry_articles.summarize", return_value=dict(summary="回収", tags=[]))
        self.assertEqual(app.api("rss-recover", dict(request, selection=selection))["recovered"], 1)
        self.assertEqual(self.saved()["dailyHistory"], saved["dailyHistory"])

    def test_daily_rss_includes_overflow_and_checks_concurrent_edits_at_commit(self):
        snapshot = app.store("load", {})
        daily = snapshot["state"]["settings"]["daily"]
        daily.update(sites=["OpenAI"], feeds=[], terms=["Codex"], officialRss=True)
        app.store("save", snapshot)
        links = [f"https://openai.com/index/article-{i}" for i in range(12)]
        rows = "".join(f"<item><title>Codex</title><link>{link}</link>"
                       f"<pubDate>2026-12-18T09:{i:02}:00+09:00</pubDate></item>"
                       for i, link in enumerate(links))

        def read(link, **kwargs):
            if kwargs.get("feed"):
                return dict(xml="<rss><channel>" + rows + "</channel></rss>")
            return self.preview(link)

        self.replace("collect.stamp", return_value="2026-12-19 08:10")
        self.replace("collect.search", return_value=[])
        fetch = self.replace("collect.preview", side_effect=read)
        pending = app.collect_due(*app.due_settings())
        self.assertEqual(fetch.call_count, 11)  # One feed and the ten newest articles.
        self.assertCountEqual(self.sent, [f"article-{i}" for i in range(2, 12)])

        # Another tab saves the oldest article and discards the newest before the daily write.
        edit = app.store("load", {})
        edit["state"]["items"].append(dict(self.preview(links[0]), key=app.identify(links[0])))
        edit["state"]["removed"].append(app.identify(links[-1]))
        app.store("save", edit)
        app.store("daily", pending)
        saved = self.saved()
        self.assertCountEqual([item["url"] for item in saved["items"]], [links[0], *links[2:11]])
        record = saved["dailyHistory"][0]["sites"]["OpenAI"]
        self.assertEqual(record["stats"]["RSS候補上限"], 2)
        self.assertEqual(record["rssCheck"], {"total": 11, "missing": 1})

    def test_daily_rss_distinguishes_empty_feed_failure_and_unchecked_site(self):
        snapshot = app.store("load", {})
        daily = snapshot["state"]["settings"]["daily"]
        daily.update(sites=["OpenAI", "Google DeepMind", "note"], feeds=[], terms=["AI"], officialRss=True)
        app.store("save", snapshot)
        self.replace("collect.search", return_value=[])
        read = self.replace("collect.preview", side_effect=[dict(xml="<rss><channel/></rss>"), ValueError("503")])
        app.store("daily", app.collect_due(*app.due_settings()))
        sites = self.saved()["dailyHistory"][0]["sites"]
        self.assertEqual(sites["OpenAI"]["rssCheck"], {"total": 0, "missing": 0})
        self.assertIsNone(sites["Google DeepMind"]["rssCheck"])
        self.assertNotIn("rssCheck", sites["note"])
        self.assertEqual(read.call_count, 2)
        self.assertEqual(self.sent, [])

    def test_manual_groups_apply_dates_per_row_and_recover_from_one_search_error(self):
        snapshot = app.store("load", {})
        prefs = snapshot["state"]["settings"]
        prefs.update(sites=["Qiita"], feeds=[], exclude=[], expanded=True)
        app.store("save", snapshot)
        search = self.replace("collect.search", side_effect=[
            [dict(url=url(str(i))) for i in range(10)], ValueError("検索エラー"),
            [dict(url=url("voice")), dict(url=url("0"))]])
        read = self.replace("collect.preview", side_effect=lambda link: dict(
            self.preview(link), posted="2026-12-18T09:00+09:00"))
        app.api("collect", dict(current=prefs, terms=[["a" * 310, "long term"], ["video"], ["tts"]],
                                period=dict(first="2026-12-17", last="2026-12-18", basis="posted")))
        bounds = " after:2026-12-15 before:2026-12-19"
        self.assertEqual([c.args for c in search.call_args_list],
                         [(q + bounds, "Qiita") for q in ("a" * 310, "video", "tts")])
        self.assertEqual(read.call_count, 11)
        self.assertEqual(self.sent, ["0", "voice"] + list("12345678"))
        self.assertEqual(len(self.saved()["items"]), 10)
        self.assertIn("検索2行目失敗", self.saved()["runs"][0]["message"])

    def test_date_bounds_skip_oversize_row_without_renumbering_failures(self):
        snapshot = app.store("load", {})
        prefs = snapshot["state"]["settings"]
        prefs.update(sites=["note"], feeds=[], exclude=[])
        app.store("save", snapshot)
        search = self.replace("collect.search", side_effect=ValueError("検索エラー"))
        app.api("collect", dict(current=prefs, terms=[["a" * 350], ["tts"]],
                                period=dict(first="2026-12-17", last="2026-12-18", basis="posted")))
        search.assert_called_once_with("tts after:2026-12-15 before:2026-12-19", "note", stats=ANY)
        report = self.saved()["runs"][0]["message"]
        self.assertIn("1行目を検索しませんでした", report)
        self.assertIn("検索2行目失敗", report)

    def test_search_limit_stops_remaining_groups_and_sites(self):
        snapshot = app.store("load", {})
        settings = snapshot["state"]["settings"]["daily"]
        settings.update(sites=["Qiita", "note"], feeds=[], terms=[["alpha"], ["beta"], ["gamma"]])
        app.store("save", snapshot)
        search = self.replace("collect.search", side_effect=[
            [dict(url=url("a"))], UsageLimitError("利用制限")])
        read = self.replace("collect.preview")
        result = app.api("collect", dict(daily=settings))
        self.assertEqual(result["stopReason"], "利用制限")
        self.assertEqual([c.args for c in search.call_args_list], [("alpha", "Qiita"), ("beta", "Qiita")])
        read.assert_not_called()
        self.assertEqual(self.sent, [])

    def test_optional_history_uses_publication_time_and_excludes_current_window(self):
        snapshot = app.store("load", {})
        snapshot["state"]["settings"]["daily"]["backfill"] = True
        snapshot["state"]["settings"]["daily"]["feeds"][0]["limit"] = 100
        app.store("save", snapshot)
        self.rows = {"start": self.rows["start"]}
        dates = dict(old="2026-12-01T12:00Z", future="2026-12-19T08:01+09:00", unknown="2026-12-14")
        history = self.replace("backfill.qiita_items_page", return_value=[
            dict(url=url(name), created="2026-10-31T12:00Z") for name in dates])
        self.replace("backfill.preview", side_effect=lambda link: dict(
            self.preview(link), posted=dates[link.split("/")[-1]]))
        summarize = self.replace("backfill.summarize", return_value=dict(summary="old", tags=[]))
        app.store("daily", app.collect_due(*app.due_settings()))
        history.assert_called_once_with("python", 1, 100)
        summarize.assert_called_once_with("old")
        self.assertEqual(self.sent, ["start"])
        saved = self.saved()
        self.assertCountEqual([x["title"] for x in saved["items"]], ["start", "old"])
        self.assertIn("通常取得 追加1件", saved["runs"][0]["message"])
        self.assertIn("過去記事「python」 追加1件", saved["runs"][0]["message"])
        self.assertEqual(saved["dailyHistory"][0]["sites"]["Qiita"]["added"], 1)
        self.assertEqual([x["title"] for x in saved["undated"].values()], ["unknown"])

    def test_calendar_selects_japan_midnight_to_midnight_and_keeps_one_row_per_url(self):
        self.rows = dict(before="2026-12-17T14:59:59Z", midnight="2026-12-17T15:00Z",
                         morning="2026-12-18T08:00+09:00", night="2026-12-18T23:59:59+09:00",
                         next="2026-12-18T15:00Z", unknown="2026-12-18")
        request = dict(daily=self.settings, period=dict(first="2026-12-18", last="2026-12-18", basis="posted"))
        app.api("collect", request)
        app.api("collect", request)
        saved = self.saved()
        self.assertCountEqual(self.sent, ["midnight", "morning", "night"])
        self.assertCountEqual([(x["url"], x["posted"]) for x in saved["items"]],
                              [(url("midnight"), "2026-12-18T00:00+09:00"),
                               (url("morning"), "2026-12-18T08:00+09:00"),
                               (url("night"), "2026-12-18T23:59:59+09:00")])
        self.assertIn("2026-12-18 00:00以上〜2026-12-19 00:00未満", saved["runs"][0]["message"])
        self.assertIsNone(saved["collectionHistory"][0]["clock"])
        self.assertEqual(saved["collectionHistory"][0]["observed"], ["2026-12-18"])
        with self.assertRaises(ValueError):
            collection_period({}, selection=dict(first="2026-12-20", last="2026-12-20", basis="posted"))

    def test_calendar_and_scheduled_results_keep_their_own_date_ranges(self):
        app.store("daily", app.collect_due(*app.due_settings()))
        selected = dict(first="2026-12-19", last="2026-12-19", basis="posted")
        app.api("collect", dict(daily=self.settings, period=selected))
        manual, scheduled = self.saved()["collectionHistory"]
        self.assertEqual((manual["clock"], manual["closed"]), (None, "2026-12-18"))
        self.assertEqual((scheduled["clock"], scheduled["closed"]), ("08:00", "2026-12-19"))
        self.assertCountEqual(self.sent, ["start", "end", "next"])
        with self.assertRaises(ValueError):
            app.api("collect", dict(daily=self.settings, period=dict(selected, basis="acquired")))

    def test_invalid_range_stops_before_access(self):
        for first, last in [("2026-12-20", "2026-12-19"), ("2026-12-19", "2026-12-21")]:
            with self.assertRaises(ValueError):
                app.api("collect", dict(daily=self.settings, period=dict(first=first, last=last)))
        self.assertEqual(self.sent, [])
        self.pages.assert_not_called()

    def test_calendar_retries_overlap_without_overwriting_other_days_or_repeating_summaries(self):
        self.rows = dict(start=self.rows["start"], early=self.rows["early"])
        self.pages.side_effect = ValueError("配信エラー")
        app.api("collect", dict(daily=self.settings, period=dict(first="2026-12-17", last="2026-12-19")))
        original, = self.saved()["collectionHistory"]
        self.assertEqual(original["observed"], ["2026-12-18", "2026-12-19"])
        self.assertIn("配信エラー", original["problems"]["Qiita"])
        self.pages.side_effect = None
        self.sent.clear()
        app.api("collect", dict(daily=self.settings, period=dict(first="2026-12-19", last="2026-12-19")))
        saved = self.saved()
        latest, older = saved["collectionHistory"]
        self.assertEqual(older, original)
        self.assertEqual(latest["problems"], {})
        self.assertEqual(latest["observed"], ["2026-12-19"])
        self.assertEqual(len(saved["items"]), 2)
        self.assertEqual(self.sent, [])

    def test_calendar_keeps_prior_daily_failure_when_hourly_checks_rotate_the_log(self):
        snapshot = app.store("load", {})
        message = ("定期実行　通常取得 追加1件　2026-12-18 08:00以上〜2026-12-19 08:00未満（日本時間）"
                   " / Qiita 取得失敗　本文取得失敗 / Zenn 取得成功　取得1件")
        snapshot["state"]["runs"] = [dict(stamp="2026-12-19 08:05", message=message)]
        app.store("save", snapshot)
        record, = app.api("load", {})["state"]["collectionHistory"]
        self.assertTrue(record["partial"])
        self.assertEqual((record["first"], record["last"]), ("2026-12-19", "2026-12-19"))
        self.rows = {}
        state = self.saved()
        hourly = app.collect_saved(state, self.settings, hourly=True, scheduled=True)
        for _ in range(31):
            app.apply_collection(state, self.settings, None, hourly, hourly=True)
        self.assertEqual(len(state["runs"]), 30)
        self.assertEqual(state["collectionHistory"], [record])
        self.assertEqual(state["trackedAfter"], "2026-12-19")

    def test_legacy_calendar_recognizes_multiword_source_names(self):
        header = "定期実行　通常取得 追加1件　2026-12-18 08:00以上〜2026-12-19 08:00未満（日本時間） / "
        for details in ("Qiita 取得失敗　本文取得失敗 / Google DeepMind 取得成功　取得1件",
                        "Qiita 取得成功　取得1件 / Mistral AI 取得失敗　検索失敗"):
            with self.subTest(details=details):
                run = dict(stamp="2026-12-19 08:05", message=header + details)
                record, = previous_collections(dict(runs=[run]))
                self.assertTrue(record["partial"])

    def test_calendar_reports_interrupted_summary_and_skipped_sources(self):
        snapshot = app.store("load", {})
        settings = snapshot["state"]["settings"]["daily"]
        settings["sites"].append("Zenn")
        app.store("save", snapshot)
        self.rows = dict(start=self.rows["start"])
        self.replace("collect.summarize", side_effect=UsageLimitError("上限"))
        app.api("collect", dict(daily=settings))
        record, = self.saved()["collectionHistory"]
        self.assertIn("上限", record["problems"]["Qiita"])
        self.assertIn("中断", record["problems"]["Zenn"])

    def test_saved_dates_digest_and_question_do_not_rewrite_items(self):
        snapshot = app.store("load", {})
        entries = [dict(date="2026-12-18", posted=value, key=name, title=name, url=url(name), s="Qiita",
                        text=name, tags=[], history=[], summary=name, summaryFailed=name=="end")
                   for name, value in self.rows.items()]
        snapshot["state"]["items"] = entries
        version = app.store("save", snapshot)["version"]
        digest = self.replace("app.daily_digest", return_value="digest")
        app.api("digest", dict(version=version, date="2026-12-19", basis="posted"))
        self.assertEqual(digest.call_args.args[0], ["next"])
        app.api("digest", dict(version=version, date="2026-12-18", basis="acquired"))
        self.assertCountEqual(digest.call_args.args[0], ["start", "early", "next", "naive", "missing", "day"])
        confirmed = digest.call_args.args[0]
        app.api("digest", dict(version=version, date="2026-12-18"))
        self.assertEqual(digest.call_args.args[0], confirmed)
        digest.reset_mock()
        with self.assertRaises(ValueError):
            app.api("digest", dict(version=version, date="2026-12-19", basis="posted", keys=["other"]))
        digest.assert_not_called()
        with patch.object(library, "answer_points", return_value=[]) as answer:
            app.api("answer", dict(version=version, question="記事は？", scan=True, basis="posted",
                                   groups=[dict(keys=["start", "end"], label="対象")]))
        rows = answer.call_args.args[0]
        self.assertEqual([(r["keys"], r["ref"]["date"]) for r in rows],
                         [(["start"], "2026-12-18"), (["end"], "2026-12-19")])
        with patch.object(library, "answer_points", return_value=[]) as answer:
            app.api("answer", dict(version=version, question="旧画面", scan=True,
                                   groups=[dict(keys=["start"], label="対象")]))
        self.assertEqual(answer.call_args.args[0][0]["ref"]["date"], "2026-12-18")
        self.assertEqual(self.saved()["items"], entries)

    def test_custom_cutoff_and_year_change(self):
        self.assertEqual(posting_day("2026-12-31T23:29:59Z", "08:30"), "2027-01-01")
        self.assertEqual(posting_day("2026-12-31T23:30:00Z", "08:30"), "2027-01-02")
        self.assertEqual(posting_day("2026-12-18T08:00:00.1+0900", "08:00"), "2026-12-19")
        self.assertEqual(collection_period({}).clock, "08:00")
        self.assertEqual(collection_period(dict(daily=dict(time="08:30")), hourly=True).first, "2026-12-19")
        for posted in ("2026-12-19", "2026-12-19T08:00", "2026-02-29T01:00Z", "2026-01-01T12:00+01:60"):
            self.assertEqual(posting_day(posted, "08:00"), "")
