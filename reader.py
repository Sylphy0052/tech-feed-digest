"""Bounded public page reader. Connect to the checked address even after DNS changes."""
import gzip
import http.client
import io
import ipaddress
import os
import re
import socket
import ssl
import time
import subprocess
import json
import sys
import zlib
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, quote


JST = timezone(timedelta(hours=9))


def stamp():
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M")


def posting_time(value):
    value = value.strip()
    try:
        if len(value) == 10:
            return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
        if not re.fullmatch(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d)?(?:\.\d+)?"
                            r"(?:Z|[+-](?:[01]\d|2[0-3]):?[0-5]\d)?", value):
            return ""
        # Python 3.10 needs a colon in the offset and fixed-width fractions.
        value = re.sub(r"\.\d+", "", value)
        value = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", value)
        posted = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if posted.tzinfo:
            posted = posted.astimezone(JST)
        return posted.isoformat(timespec="seconds" if value[16:17] == ":" else "minutes")
    except (ValueError, OverflowError):
        return ""


def prefer_posted(previous, candidate):
    # A date alone must not replace a known publication time.
    def precision(value):
        if not value:
            return 0
        if len(value) <= 10:
            return 1
        zoned = re.search(r"(?:Z|[+-]\d{2}:?\d{2})$", value)
        return (4 if zoned else 2) + (value[16:17] == ":")

    return candidate if precision(candidate) >= precision(previous) else previous


class Article(HTMLParser):
    def __init__(self, qiita_id=None):
        super().__init__()
        self.qiita_id = qiita_id
        self.in_qiita_store = False
        self.qiita_published = ""
        self.body = []
        self.headline = []
        self.ignored = None
        self.in_title = False
        self.description = ""
        self.og_type = ""
        self.published = ""
        self.in_json = False
        self.meta_date = ""

    def handle_starttag(self, tag, attrs):
        if self.ignored:
            return
        if tag in {"script", "style", "svg", "noscript", "nav", "footer", "template"}:
            self.ignored = tag
            props = dict(attrs)
            self.in_json = tag == "script" and props.get("type") == "application/ld+json"
            self.in_qiita_store = (self.qiita_id is not None and tag == "script" and props.get("type") == "application/json"
                                   and props.get("data-js-react-on-rails-store") == "AppStoreWithReactOnRails")
        if tag == "title":
            self.in_title = True
        if tag in ("meta", "time"):
            props = dict(attrs)
            kind = props.get("property") or props.get("name") or props.get("itemprop")
            if kind in ("article:published_time", "datePublished", "pubdate"):
                if tag == "meta" and not self.meta_date:
                    self.meta_date = props.get("content") or ""
                elif not self.published:
                    self.published = props.get("datetime") or ""
            if kind == "og:type" and not self.og_type:
                self.og_type = props.get("content") or ""
            if props.get("property") == "og:description" or props.get("name") == "description":
                self.description = props.get("content") or ""

    def handle_endtag(self, tag):
        if tag == self.ignored:
            self.ignored = None
            self.in_json = False
            self.in_qiita_store = False
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_qiita_store:
            self.qiita_published = qiita_publication(data, self.qiita_id) or self.qiita_published
        if self.in_json and not self.published:
            match = re.search(r'"datePublished"\s*:\s*"(\d{4}-\d\d-\d\d[^"]{0,30})"', data)
            if match:
                self.published = match[1]
        if not self.ignored and data.strip():
            (self.headline if self.in_title else self.body).append(data.strip())


def qiita_publication(data, article_id):
    # The article's JSON-LD datePublished can be the creation time of a draft.
    try:
        item = json.loads(data)["article"]["article"]
    except (ValueError, TypeError, KeyError, RecursionError):
        return ""
    if not isinstance(item, dict) or item.get("uuid") != article_id:
        return ""
    value = item.get("publishedAt")
    return posting_time(value) if isinstance(value, str) else ""


def published_date(article, text):
    if article.qiita_id:
        return article.qiita_published
    # A later <time> may describe a related story rather than the article.
    posted = prefer_posted(posting_time(article.published), posting_time(article.meta_date))
    if posted:
        return posted
    for line in text[:1500].splitlines():
        if 10 <= len(line) <= 18 and re.search(r"\d{4}", line):
            for fmt in ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y", "%Y-%m-%d"):
                try:
                    return datetime.strptime(line, fmt).date().isoformat()
                except ValueError:
                    continue
    return ""


MAX_BODY = 2_000_000
# A tag response includes both Markdown and rendered HTML for up to 100 posts.
QIITA_API_MAX_BODY = 16_000_000
# One day of cs.AI papers alone is about 2 MB.
ARXIV_MAX_BODY = 16_000_000
# The longest changelog page is about 2 MB, but Codex carries every past entry in one feed of about 5 MB.
CHANGELOG_MAX_BODY = 4_000_000
CODEX_MAX_BODY = 16_000_000
CODEX_FEED = "https://learn.chatgpt.com/docs/changelog/rss.xml"


def decode_body(content, encoding, limit=MAX_BODY):
    encoding = encoding.strip().lower()
    if encoding in ("gzip", "x-gzip") or content.startswith(b"\x1f\x8b"):
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(content)) as stream:
                content = stream.read(limit + 1)
        except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
            raise ValueError("gzipの本文を展開できませんでした。") from exc
        if len(content) > limit:
            raise ValueError("展開後の本文がサイズ上限を超えました。")
    elif encoding not in ("", "identity"):
        raise ValueError("未対応の圧縮形式です。")
    text = content.decode("utf-8", errors="replace")
    if not text or "\x00" in text or text.count("\ufffd") > max(3, len(text) // 100):
        raise ValueError("本文の文字コードを読み取れませんでした。")
    return text


def address(host, port):
    if not host or "." not in host or not re.fullmatch(r"[a-zA-Z0-9.-]+", host):
        raise ValueError("公開ホスト名が必要です。")
    records = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    ips = [ipaddress.ip_address(r[4][0]) for r in records]
    if not ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved or
                      ip in ipaddress.ip_network("192.0.0.0/24") for ip in ips):
        raise ValueError("内部ネットワークには接続できません。")
    return str(ips[0])


class ArticleBody(HTMLParser):
    """Extract the stable article container without navigation, votes or comments."""
    BLOCKS = {"p", "div", "li", "br", "tr", "td", "th", "blockquote", "hr",
              "h1", "h2", "h3", "h4", "h5", "h6", "pre"}

    def __init__(self, marker, *, by_id=False):
        super().__init__()
        self.marker = marker
        self.by_id = by_id
        self.depth = 0
        self.done = False
        self.pre = False
        self.ignored = None
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if self.done or self.ignored:
            return
        if tag == "div":
            props = dict(attrs)
            matches = (props.get("id") == self.marker if self.by_id
                       else self.marker in (props.get("class") or "").split())
            if self.depth or matches:
                self.depth += 1
        if not self.depth:
            return
        if tag in ("script", "style", "button", "svg", "noscript"):
            self.ignored = tag
        if tag in self.BLOCKS:
            self.parts.append("\n")
        if tag == "pre":
            self.pre = True

    def handle_endtag(self, tag):
        if self.ignored:
            if tag == self.ignored:
                self.ignored = None
            return
        if not self.depth:
            return
        if tag in self.BLOCKS:
            self.parts.append("\n")
        if tag == "pre":
            self.pre = False
        if tag == "div":
            self.depth -= 1
            self.done = not self.depth

    def handle_data(self, data):
        if self.depth and not self.ignored:
            self.parts.append(data if self.pre else re.sub(r"\s+", " ", data))

    def text(self):
        if not self.done:
            return ""
        return re.sub(r"\n(?:[ \t]*\n)+", "\n", "".join(self.parts)).strip("\n")


OFFICIAL_RSS = {
    "OpenAI": "https://openai.com/news/rss.xml",
    "Google DeepMind": "https://deepmind.google/blog/rss.xml",
    "Mistral AI": "https://mistral.ai/news/rss",
}
NOTE_TAG_FEED = re.compile(r"https://note\.com/hashtag/[\w-]{1,80}/rss")
BLOG_FEEDS = {"Rust Blog": "https://blog.rust-lang.org/feed.xml", "Go Blog": "https://go.dev/blog/feed.atom"}
REPOSITORY = r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/(?!\.{1,2}(?:/|$))[a-zA-Z0-9._-]{1,100}"
RELEASE_FEED = re.compile(rf"https://api\.github\.com/repos/({REPOSITORY})/releases\?per_page=([1-9]\d?|100)", re.ASCII)
POPULAR_FEED = re.compile(r"https://api\.github\.com/search/repositories\?q=[A-Za-z0-9%._~-]{1,1000}"
                          r"&sort=stars&order=desc&per_page=100", re.ASCII)
README_FEED = re.compile(rf"https://api\.github\.com/repos/{REPOSITORY}/readme", re.ASCII)
ARXIV_FEEDS = tuple("https://rss.arxiv.org/rss/" + fields for fields in ("cs.AI+cs.SE", "cs.CL+cs.SD+eess.AS", "cs.CV"))
DAILY_PAPERS = re.compile(r"https://huggingface\.co/api/daily_papers\?date=\d{4}-\d\d-\d\d&limit=100&p=\d", re.ASCII)
README_TYPE = "application/vnd.github.raw+json"
FEED_TYPES = ("application/atom+xml", "application/rss+xml", "application/xml", "text/xml")
# Official changelogs and the content types each one may answer with.
CHANGELOGS = {
    "https://platform.claude.com/docs/en/release-notes/overview.md": ("text/markdown",),
    "https://code.claude.com/docs/en/changelog.md": ("text/markdown",),
    "https://claude.com/changelog/rss.xml": FEED_TYPES,
    "https://developers.openai.com/api/docs/changelog.md": ("text/markdown",),
    CODEX_FEED: FEED_TYPES,
    "https://help.openai.com/en/articles/9624314-model-release-notes": ("text/html",),
    "https://help.openai.com/en/articles/6825453-chatgpt-release-notes": ("text/html",),
}
# Page lists used to find new guides, and the guides themselves as Markdown.
GUIDE_LISTS = {
    "https://platform.claude.com/llms.txt": ("text/plain",),
    "https://code.claude.com/docs/llms.txt": ("text/plain",),
    "https://developers.openai.com/api/docs/llms.txt": ("text/plain",),
    "https://developers.openai.com/sitemap-0.xml": FEED_TYPES,
    "https://learn.chatgpt.com/docs/llms.txt": ("text/plain",),
    "https://learn.chatgpt.com/chatgpt-sitemap-0.xml": FEED_TYPES,
}
GUIDE_PAGE = re.compile(r"https://(?:platform\.claude\.com/docs|code\.claude\.com/docs|developers\.openai\.com"
                        r"|learn\.chatgpt\.com)(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)+\.md", re.ASCII)
CLAUDE_UPDATE = re.compile(r"https://claude\.com/changelog/[a-z0-9][a-z0-9-]{0,200}", re.ASCII)


class RateLimited(ValueError):
    def __init__(self, host, status=429):
        super().__init__(f"アクセス制限のため取得を停止しました（HTTP {status}）。")
        self.status = status
        self.host = host


class TemporaryConnectionError(ValueError):
    """A connection failure that may clear on a fresh request."""


class DuplicatePage(ValueError):
    """The same HTTP request was already made during this research run."""


def qiita_items(content):
    rows = json.loads(content)
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValueError("Qiita APIの記事一覧を読めませんでした。")
    items = []
    for row in rows:
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str)
                                               for k in ("url", "title", "created_at", "body")):
            raise ValueError("Qiita APIの記事形式が異なります。")
        updated = row.get("updated_at")
        items.append(dict(url=row["url"], title=row["title"][:200], text=row["body"][:2000],
                          created=row["created_at"], updated=updated if isinstance(updated, str) else ""))
    return {"items": items}


def note_url(url):
    target = urlsplit(url)
    if (target.scheme == "https" and target.netloc == "note.com"
            and re.fullmatch(r"/[a-zA-Z0-9_]+/n/n[0-9a-f]{12}/?", target.path)):
        return "https://note.com" + target.path.rstrip("/")
    return ""


def google_blog_redirect(source, destination):
    # Only the original DeepMind permalink may redirect to a Google blog article.
    target = urlsplit(destination)
    return (re.fullmatch(r"https://deepmind\.google/blog/[\w-]+/?", source, re.ASCII)
            and target.scheme == "https" and target.netloc == "blog.google"
            and re.fullmatch(r"/(?:innovation-and-ai|technology|products)/(?:[a-z0-9-]+/)+[a-z0-9-]+/?",
                             target.path))


def read_page(url, feed=False, qiita=False, limited_hosts=(), visited=None, visit_fd=None, check_length=False,
              same_article=False):
    deadline = time.monotonic() + 15
    original = url
    origin = urlsplit(url).hostname
    releases = feed and RELEASE_FEED.fullmatch(original)
    popular = feed and POPULAR_FEED.fullmatch(original)
    readme = feed and README_FEED.fullmatch(original)
    github = releases or popular or readme
    arxiv = feed and original in ARXIV_FEEDS
    papers = feed and DAILY_PAPERS.fullmatch(original)
    changelog = (CHANGELOGS.get(original) or GUIDE_LISTS.get(original)
                 or (("text/markdown",) if GUIDE_PAGE.fullmatch(original) else None)) if feed else None
    for _ in range(5):
        target = urlsplit(url)
        if (len(url) > 3000 or target.scheme not in ("https", "http") or target.username is not None
                or "\\" in url or any(ord(c) < 32 for c in url)):
            raise ValueError("公開HTTP/HTTPSのURLが必要です。")
        port = 443 if target.scheme == "https" else 80
        if target.port not in (None, port):
            raise ValueError("標準ポートのURLを指定してください。")
        host = target.hostname
        if qiita and (target.scheme != "https" or target.netloc != "qiita.com"
                      or not re.fullmatch(r"/api/v2/tags/[^/]+/items", target.path)):
            raise ValueError("Qiita APIのURLを確認してください。")
        if feed:
            fixed = url == original and (url in OFFICIAL_RSS.values() or NOTE_TAG_FEED.fullmatch(url)
                                         or github or arxiv or papers or changelog or url in BLOG_FEEDS.values())
            direct = target.scheme == "https" and host == origin and host in ("qiita.com", "zenn.dev")
            if not fixed and not direct:
                raise ValueError("配信元のURLを確認してください。")
        # Check every redirect before DNS, including absolute names ending in a dot.
        hostname = (host or "").rstrip(".")
        if hostname in limited_hosts:
            raise RateLimited(hostname)
        path = quote(target.path or "/", safe="/%:@+;=")
        if target.query:
            path += "?" + quote(target.query, safe="=&%+/:,")
        # Fragments and explicit default ports do not change the HTTP request.
        request_url = f"{target.scheme}://{hostname}{path}"
        if visited is not None:
            if request_url in visited:
                raise DuplicatePage()
            visited.append(request_url)
            if visit_fd is not None:
                os.write(visit_fd, (request_url + "\n").encode())
        ip = address(host, port)
        conn = http.client.HTTPConnection(host, port, timeout=6)
        try:
            conn.sock = socket.create_connection((ip, port), timeout=6)
            if target.scheme == "https":
                conn.sock = ssl.create_default_context().wrap_socket(conn.sock, server_hostname=host)
            accept = ", ".join(FEED_TYPES) if feed else "text/html"
            if qiita or releases or popular or papers:
                accept = "application/json"
            elif readme:
                accept = README_TYPE
            elif changelog:
                accept = ", ".join(changelog)
            conn.request("GET", path, headers={"User-Agent": "TechDigest/1.0", "Accept": accept})
            response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                if qiita:
                    raise ValueError("Qiita APIの転送先には接続できません。")
                if feed and (github or arxiv or papers or changelog or original in BLOG_FEEDS.values()):
                    raise ValueError("購読先からの転送は許可していません。")
                destination = urljoin(url, response.getheader("Location"))
                if same_article and destination.rstrip("/") != url.rstrip("/"):
                    if not google_blog_redirect(url, destination):
                        raise ValueError("記事の転送先を確認できませんでした。")
                    destination = destination.split("#", 1)[0].split("?", 1)[0]
                url = destination
                continue
            # GitHub also answers 403 with Retry-After when requests arrive too quickly.
            if response.status == 429 or (github and response.status == 403 and
                                          (response.getheader("X-RateLimit-Remaining") == "0"
                                           or response.getheader("Retry-After"))):
                raise RateLimited(hostname, response.status)
            if readme and response.status == 404:
                return {"readme": ""}
            if (arxiv or papers or changelog) and response.status in (500, 502, 503, 504):
                raise TemporaryConnectionError(f"配信元で一時的な障害が起きています（HTTP {response.status}）。")
            if response.status != 200:
                raise ValueError(f"ページを取得できません（HTTP {response.status}）。")
            if releases:
                if response.headers.get_content_type() != "application/json":
                    raise ValueError("GitHubのリリース一覧を取得できませんでした。")
            elif popular or readme:
                if response.headers.get_content_type() != ("application/json" if popular else README_TYPE):
                    raise ValueError("GitHubの応答形式が異なります。")
            elif papers:
                if response.headers.get_content_type() != "application/json":
                    raise ValueError("Hugging Faceの応答形式が異なります。")
            elif changelog:
                if response.headers.get_content_type() not in changelog:
                    raise ValueError("更新履歴の応答形式が異なります。")
            elif feed:
                mime = response.headers.get_content_type()
                if mime not in FEED_TYPES and not (url == OFFICIAL_RSS["Mistral AI"] and mime == "text/plain"):
                    raise ValueError("RSSまたはAtomを取得できませんでした。")
            if qiita and response.headers.get_content_type() != "application/json":
                raise ValueError("Qiita APIの応答形式が異なります。")
            if not feed and not qiita and response.headers.get_content_type() not in (
                    "text/html", "application/xhtml+xml", "text/plain"):
                raise ValueError("HTMLとテキストだけを確認できます。")
            content = bytearray()
            limit = (QIITA_API_MAX_BODY if qiita else ARXIV_MAX_BODY if arxiv
                     else CODEX_MAX_BODY if changelog and original == CODEX_FEED
                     else CHANGELOG_MAX_BODY if changelog else MAX_BODY)
            while len(content) < limit:
                if time.monotonic() > deadline:
                    raise TemporaryConnectionError("ページの読み込みが時間切れになりました。")
                chunk = response.read1(min(16384, limit - len(content)))
                if not chunk:
                    # read1 can return EOF with bytes still due under Content-Length.
                    if (check_length or arxiv or papers or changelog) and response.length:
                        raise http.client.IncompleteRead(bytes(content), response.length)
                    break
                content.extend(chunk)
            if (arxiv or changelog) and len(content) == limit:
                raise ValueError(f"配信が読み取り上限（{limit // 1_000_000}MB）に達したため使いませんでした。")
            if readme and not content:
                return {"readme": ""}
            html = decode_body(content, response.getheader("Content-Encoding", ""), limit)
            if qiita:
                return qiita_items(html)
            if releases:
                if len(content) == limit:
                    raise ValueError("リリース一覧が大きすぎます。対象件数を減らしてください。")
                try:
                    return {"releases": json.loads(html)}
                except (ValueError, RecursionError) as exc:
                    raise ValueError("GitHubのリリース一覧を読めませんでした。") from exc
            if popular:
                try:
                    return {"popular": json.loads(html)}
                except (ValueError, RecursionError) as exc:
                    raise ValueError("GitHubの検索結果を読めませんでした。") from exc
            if papers:
                try:
                    return {"papers": json.loads(html)}
                except (ValueError, RecursionError) as exc:
                    raise ValueError("Hugging Faceの論文一覧を読めませんでした。") from exc
            if readme:
                return {"readme": html[:32000]}
            if changelog:
                return {"changelog": html}
            if feed:
                return {"xml": html}
            qiita_id = None
            if host in ("qiita.com", "www.qiita.com"):
                match = re.fullmatch(r"/[^/]+/items/([\w-]+)/?", target.path)
                if match:
                    qiita_id = match.group(1)
            article = Article(qiita_id)
            article.feed(html)
            google_blog = same_article and origin == "deepmind.google" and host == "blog.google"
            if google_blog and article.og_type != "article":
                raise ValueError("転送先がGoogle公式ブログの個別記事ではありません。")
            text = "\n".join(article.body) or article.description
            full = bool(article.body)
            body = None
            marker = {"qiita.com": "mdContent-inner", "zenn.dev": "znc"}.get(host)
            if marker and re.fullmatch(r"/[^/]+/(items|articles)/[^/]+/?", target.path):
                body = ArticleBody(marker)
            elif host == "note.com" and note_url(url):
                body = ArticleBody("note-body", by_id=True)
            elif CLAUDE_UPDATE.fullmatch(url):
                # The rest of the page lists other updates, which change every day.
                body = ArticleBody("text-rich-text--article")
            if body:
                body.feed(html)
                text = body.text()
                full = bool(text.strip())
                if not full:
                    text = article.description
            if len(text.strip()) < 30:
                raise ValueError("公開本文が不足しています。")
            return {"title": " ".join(article.headline)[:200] or host,
                    "text": text[:32000], "url": original if google_blog else url, "fullText": full,
                    "posted": published_date(article, "" if host == "note.com" else text)}
        finally:
            conn.close()
    raise ValueError("転送回数の上限に達しました。")


def preview(url, *, feed=False, qiita=False, limited_hosts=(), timeout=15, visited=None, check_length=False,
            same_article=False):
    # Include DNS, TLS and redirects in the same wall-clock limit.
    args = [sys.executable, "-I", __file__] + (["--feed"] if feed else [])
    request = {"url": url, "limited_hosts": list(limited_hosts), "qiita": qiita}
    if check_length:
        request["check_length"] = True
    if same_article:
        request["same_article"] = True
    with ExitStack() as stack:
        fds = ()
        if visited is not None:
            # Retain each hop even when a slow response forces us to kill the worker.
            visits = stack.enter_context(os.fdopen(os.memfd_create("page-visits"), "r"))
            fds = (visits.fileno(),)
            request.update(visited=visited, visit_fd=visits.fileno())
        try:
            job = subprocess.run(args, input=json.dumps(request), text=True, pass_fds=fds,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=min(15, timeout))
        except subprocess.TimeoutExpired as exc:
            raise TemporaryConnectionError("ページ取得の制限時間に達しました。") from exc
        finally:
            if visited is not None:
                visits.seek(0)
                visited.extend(visits.read().splitlines())
    if job.returncode:
        raise ValueError("公開ページを読み取れませんでした。")
    result = json.loads(job.stdout)
    if result.get("duplicate"):
        raise DuplicatePage()
    if "limited_host" in result:
        raise RateLimited(result["limited_host"], result.get("status", 429))
    if "error" in result:
        error = TemporaryConnectionError if result.get("temporary") else ValueError
        exc = error(result["error"])
        exc.category = result.get("category")
        raise exc
    return result


def read_request(stream, *, feed):
    try:
        return read_page(**json.load(stream), feed=feed)
    except DuplicatePage:
        return {"duplicate": True}
    except RateLimited as error:
        return {"limited_host": error.host, "status": error.status}
    except (OSError, http.client.HTTPException) as error:
        temporary = (isinstance(error, (TimeoutError, ConnectionError, http.client.IncompleteRead))
                     or isinstance(error, socket.gaierror) and error.errno == socket.EAI_AGAIN)
        # Keep the class, never the exception text (it may contain addresses or headers).
        return {"error": "公開ページへの接続に失敗しました。", "temporary": temporary,
                "category": type(error).__name__}
    except ValueError as error:
        return {"error": str(error)[:120], "temporary": isinstance(error, TemporaryConnectionError)}


if __name__ == "__main__":
    print(json.dumps(read_request(sys.stdin, feed="--feed" in sys.argv)))
