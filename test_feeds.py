"""Direct feed collection with scripted HTTP responses and no external calls."""
import http.client
import io
import json
import socket
import ssl
import subprocess
import unittest
from unittest.mock import Mock, patch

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
    entries = "".join(f"<entry><link href='{prefix}{name}'/><summary>excerpt {name}</summary></entry>"
                      for name in names)
    return response(f"<feed>{entries}</feed>", mime="application/atom+xml")


def article(marker="mdContent-inner"):
    return response(f'<div class="{marker}">{FULL_TEXT}</div>')


def run_reader(args, *, input, **kwargs):
    # Keep both sides of the subprocess JSON protocol and the actual reader checks.
    result = reader.read_request(io.StringIO(input), feed="--feed" in args)
    return subprocess.CompletedProcess(args, 0, stdout=json.dumps(result))


class FeedRetry(unittest.TestCase):
    def fetch(self, *replies, site="Qiita", current=lambda: True, deleted=None, waiting=None):
        kind = "qiitaTags" if site == "Qiita" else "zennTopics"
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

        with (patch("reader.subprocess.run", side_effect=run_reader),
              patch("reader.address"), patch("reader.socket.create_connection"),
              patch("reader.ssl.create_default_context"), patch("reader.http.client.HTTPConnection") as conn,
              patch("feeds.sleep", side_effect=wait), patch("collect.summarize", side_effect=summarize)):
            conn.return_value.request.side_effect = lambda method, path, **kw: self.events.append(path)
            conn.return_value.getresponse.side_effect = replies
            return collect.collect(settings, dict(items=[], removed=[]), current, deleted)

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
                self.assertIn("取得失敗1件", result["sites"]["Qiita"]["details"])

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
                self.assertIn("取得失敗2件", result["sites"]["Zenn"]["details"])

    def test_settings_changed_during_wait_stops_collection(self):
        settings = {"enabled": True}
        result = self.fetch(feed("ab"), TimeoutError(), waiting=settings.clear, current=lambda: bool(settings))
        self.assertEqual(self.events, ["/tags/python/feed", "/example/items/a", 1])
        self.assertEqual(result["items"], [])
        self.assertEqual(self.sent, [])

    def test_deletion_during_wait_skips_only_deleted_article(self):
        removed = set()
        result = self.fetch(feed("ab"), TimeoutError(), article(), deleted=removed.__contains__,
                            waiting=lambda: removed.add("https://qiita.com/example/items/a"))
        self.assertEqual(self.events, ["/tags/python/feed", "/example/items/a", 1, "/example/items/b"])
        self.assertEqual(self.sent, [FULL_TEXT])
        self.assertEqual([page["url"] for page in result["items"]], ["https://qiita.com/example/items/b"])
        self.assertEqual(result["sites"]["Qiita"]["errors"], "")

    def test_feed_itself_is_not_retried(self):
        result = self.fetch(TimeoutError())
        self.assertEqual(self.events, ["/tags/python/feed"])
        self.assertEqual(result["failedFeeds"], ["https://qiita.com/tags/python/feed"])
        self.assertEqual(result["items"], [])
