"""Bounded public page reader. Connect to the checked address even after DNS changes."""
import http.client
import ipaddress
import re
import socket
import ssl
import time
import subprocess
import json
import sys
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, quote


class Article(HTMLParser):
    def __init__(self):
        super().__init__()
        self.body = []
        self.headline = []
        self.ignored = None
        self.in_title = False
        self.description = ""

    def handle_starttag(self, tag, attrs):
        if self.ignored:
            return
        if tag in {"script", "style", "svg", "noscript", "nav", "footer", "template"}:
            self.ignored = tag
        if tag == "title":
            self.in_title = True
        if tag == "meta":
            props = dict(attrs)
            if props.get("property") == "og:description" or props.get("name") == "description":
                self.description = props.get("content") or ""

    def handle_endtag(self, tag):
        if tag == self.ignored:
            self.ignored = None
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if not self.ignored and data.strip():
            (self.headline if self.in_title else self.body).append(data.strip())


def address(host, port):
    if not host or "." not in host or not re.fullmatch(r"[a-zA-Z0-9.-]+", host):
        raise ValueError("公開ホスト名が必要です。")
    records = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    ips = [ipaddress.ip_address(r[4][0]) for r in records]
    if not ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved or
                      ip in ipaddress.ip_network("192.0.0.0/24") for ip in ips):
        raise ValueError("内部ネットワークには接続できません。")
    return str(ips[0])


def read_page(url):
    deadline = time.monotonic() + 15
    for _ in range(5):
        target = urlsplit(url)
        if (len(url) > 3000 or target.scheme not in ("https", "http") or target.username is not None
                or "\\" in url or any(ord(c) < 32 for c in url)):
            raise ValueError("公開HTTP/HTTPSのURLが必要です。")
        port = 443 if target.scheme == "https" else 80
        if target.port not in (None, port):
            raise ValueError("標準ポートのURLを指定してください。")
        host = target.hostname
        ip = address(host, port)
        conn = http.client.HTTPConnection(host, port, timeout=6)
        try:
            conn.sock = socket.create_connection((ip, port), timeout=6)
            if target.scheme == "https":
                conn.sock = ssl.create_default_context().wrap_socket(conn.sock, server_hostname=host)
            path = quote(target.path or "/", safe="/%:@+;=")
            if target.query:
                path += "?" + quote(target.query, safe="=&%+/:,")
            conn.request("GET", path, headers={"User-Agent": "TechDigest/1.0", "Accept": "text/html"})
            response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                url = urljoin(url, response.getheader("Location"))
                continue
            if response.status != 200:
                raise ValueError(f"ページを取得できません（HTTP {response.status}）。")
            if response.headers.get_content_type() not in ("text/html", "application/xhtml+xml", "text/plain"):
                raise ValueError("HTMLとテキストだけを確認できます。")
            content = bytearray()
            while len(content) < 2_000_000:
                if time.monotonic() > deadline:
                    raise ValueError("ページの読み込みが時間切れになりました。")
                chunk = response.read1(16384)
                if not chunk:
                    break
                content.extend(chunk)
            article = Article()
            article.feed(content.decode("utf-8", errors="replace"))
            text = "\n".join(article.body) or article.description
            if len(text) < 30:
                raise ValueError("公開本文が不足しています。")
            return {"title": " ".join(article.headline)[:200] or host,
                    "text": text[:32000], "url": url}
        finally:
            conn.close()
    raise ValueError("転送回数の上限に達しました。")


def preview(url):
    # Include DNS, TLS and redirects in the same wall-clock limit.
    try:
        job = subprocess.run([sys.executable, "-I", __file__], input=url, text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("ページ取得の制限時間に達しました。") from exc
    if job.returncode:
        raise ValueError("公開ページを読み取れませんでした。")
    result = json.loads(job.stdout)
    if "error" in result:
        raise ValueError(result["error"])
    return result


if __name__ == "__main__":
    try:
        result = read_page(sys.stdin.read())
    except (OSError, http.client.HTTPException):
        result = {"error": "公開ページへの接続に失敗しました。"}
    except ValueError as error:
        result = {"error": str(error)[:120]}
    print(json.dumps(result))
