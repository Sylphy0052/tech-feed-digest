"""Create a draft at the operator-configured HTTPS destination. No redirects or retries."""
import http.client
import json
import os
from urllib.parse import urlsplit


def destination():
    url = urlsplit(os.getenv("NOTEDOCK_URL", ""))
    if not url.hostname or not os.getenv("NOTEDOCK_TOKEN"):
        raise ValueError("送信先URLと認証情報を起動時に設定してください。")
    if url.username is not None or url.query or url.fragment or url.path not in ("", "/"):
        raise ValueError("送信先にはサーバーのルートURLを指定してください。")
    local = url.hostname in ("127.0.0.1", "localhost", "::1")
    if url.scheme != "https" and not (local and url.scheme == "http"):
        raise ValueError("送信先にはHTTPSを指定してください。")
    return url


def draft(payload):
    url = destination()
    title, content = payload["title"].strip(), payload["content"].strip()
    if not 1 <= len(title) <= 500 or not content:
        raise ValueError("タイトル（500字以内）と本文が必要です。")
    cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = cls(url.hostname, url.port, timeout=15)
    try:
        body = json.dumps({"title": title, "content_md": content, "is_draft": True})
        conn.request("POST", "/api/notes", body, {
            "Authorization": "Bearer " + os.environ["NOTEDOCK_TOKEN"],
            "Content-Type": "application/json",
        })
        response = conn.getresponse()
        if response.status not in (200, 201):
            raise ValueError(f"下書きの送信に失敗しました（HTTP {response.status}）。")
        if json.loads(response.read(65536)).get("is_draft") is not True:
            raise ValueError("保存状態が不明です。再送前に投稿先を確認してください。")
        return {"saved": True}
    except (OSError, http.client.HTTPException, json.JSONDecodeError, AttributeError) as exc:
        raise ValueError("保存状態が不明です。再送前に投稿先を確認してください。") from exc
    finally:
        conn.close()
