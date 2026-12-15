#!/usr/bin/env python3
"""Receive Ambient alert webhooks and post each alert's evidence clip into Lark, inline.

Each webhook is an HTTP POST with a JSON body. This module reads only these fields:

    {
      "events": [{
        "id":               12345,          # the alert's id; the same alert can be sent more than once
        "status":           "raised",       # only "raised" is posted; resolved and reopened are skipped
        "threat_signature": "Tailgating",
        "severity":         "Critical",
        "site":             "HQ",
        "stream":           "Lobby Cam 2",
        "link":             "https://...",  # opens the alert in Ambient
        "evidence_clip": {                  # null until the clip is ready
          "url":    "https://.../clip.mp4", # time-limited link, so download it promptly
          "format": "mp4"                   # "mp4" or "gif"
        }
      }]
    }

The request carries a shared secret in the ``x-ambient-webhook-key`` header; anything
without the right value is rejected.

The same alert can be delivered several times (retries, updates), with or without a
clip each time. Each raised alert with a clip is written to a small SQLite queue
(QUEUE_DB) before the webhook is answered, and one worker thread posts the queue to
Lark, retrying until the clip link expires. Posted alert ids stay in the queue for
KEEP_SECONDS, so repeats are ignored even across restarts. mp4 goes through Lark's video
path (inline player) and gif through the image path (Lark animates GIFs in place).

Run:
    ./ambient_webhook.py serve          # POST /webhook and GET /healthz on $PORT (default 8080)
    ./ambient_webhook.py demo <url>     # post one clip URL, no server needed

Put this behind TLS and your own reverse proxy; run exactly one copy, because the queue
is a local file.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import sqlite3
import shutil
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

import lark_video as lv

# --- configuration (all via env; nothing secret is hard-coded) ---------------
LARK_APP_ID = os.environ.get("LARK_APP_ID", "")
LARK_APP_SECRET = os.environ.get("LARK_APP_SECRET", "")
LARK_DOMAIN = os.environ.get("LARK_DOMAIN", lv.DEFAULT_DOMAIN)
LARK_CHAT_ID = os.environ.get("LARK_CHAT_ID", "")           # oc_... target chat
AMBIENT_WEBHOOK_SECRET = os.environ.get("AMBIENT_WEBHOOK_SECRET", "")
PORT = int(os.environ.get("PORT", "8080"))
QUEUE_DB = os.environ.get("QUEUE_DB", "queue.sqlite3")

# A signed URL expires; replace it when the demo stops working.
SAMPLE_CLIP_URL = os.environ.get("SAMPLE_CLIP_URL", "")

KEEP_SECONDS = 24 * 3600        # how long posted and failed alerts are remembered
NO_EXPIRY_GIVE_UP_SECONDS = 3600  # retry window when a clip has no expires_at
MAX_BODY_BYTES = 1024 * 1024

log = logging.getLogger("ambient-lark")

# One connection shared by the HTTP threads and the worker, serialised by _DB_LOCK.
_DB: Optional[sqlite3.Connection] = None
_DB_LOCK = threading.Lock()
_WAKE = threading.Event()  # set when a new alert is queued, so the worker starts at once


def open_db(path: str) -> None:
    global _DB
    _DB = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
    _DB.execute("PRAGMA journal_mode=WAL")
    _DB.execute(
        """CREATE TABLE IF NOT EXISTS alerts (
            alert_id TEXT PRIMARY KEY,
            event    TEXT NOT NULL,     -- the alert as delivered (latest delivery wins)
            state    TEXT NOT NULL,     -- pending | posted | failed
            attempts INTEGER NOT NULL DEFAULT 0,
            next_try REAL NOT NULL,
            received REAL NOT NULL,
            updated  REAL NOT NULL,
            error    TEXT
        )"""
    )


def _db(sql: str, args: tuple = ()) -> list:
    with _DB_LOCK:
        return _DB.execute(sql, args).fetchall()  # type: ignore[union-attr]


def enqueue(body: Dict[str, Any]) -> Dict[str, int]:
    """Queue every raised alert in one delivery that carries a clip. Returns counts."""
    counts = {"queued": 0, "skipped": 0}
    now = time.time()
    for event in body.get("events") or []:
        if not isinstance(event, dict):
            counts["skipped"] += 1
            continue
        alert_id = event.get("id")
        if event.get("status") != "raised":
            # Webhooks also arrive when an alert is resolved or reopened; those are not posted.
            log.info("alert %s skipped: status %s", alert_id, event.get("status"))
            counts["skipped"] += 1
            continue
        url = (event.get("evidence_clip") or {}).get("url")
        if not url or alert_id is None:
            # No clip on this delivery; a later one for the same alert may carry it.
            log.info("alert %s skipped: no clip yet", alert_id)
            counts["skipped"] += 1
            continue
        # New alert -> pending. Pending -> keep, but take this delivery's (fresher) clip
        # link. Failed -> pending again with a fresh retry budget. Posted -> untouched.
        changed = _db(
            """INSERT INTO alerts (alert_id, event, state, attempts, next_try, received, updated)
               VALUES (?, ?, 'pending', 0, ?, ?, ?)
               ON CONFLICT (alert_id) DO UPDATE SET
                 event    = excluded.event,
                 updated  = excluded.updated,
                 received = CASE WHEN state = 'failed' THEN excluded.received ELSE received END,
                 attempts = CASE WHEN state = 'failed' THEN 0 ELSE attempts END,
                 next_try = CASE WHEN state = 'failed' THEN excluded.next_try ELSE next_try END,
                 state    = 'pending'
               WHERE state != 'posted'
               RETURNING received""",
            (str(alert_id), json.dumps(event), now, now, now),
        )
        if not changed:
            log.info("alert %s skipped: already posted", alert_id)
            counts["skipped"] += 1
            continue
        if changed[0][0] == now:
            log.info("alert %s queued", alert_id)
        else:
            log.info("alert %s already queued, clip link refreshed", alert_id)
        counts["queued"] += 1
    if counts["queued"]:
        _WAKE.set()
    return counts


def _give_up_at(event: Dict[str, Any], received: float) -> float:
    """When the clip link expires, so retrying further is pointless."""
    try:
        expires = datetime.fromisoformat(event["evidence_clip"]["expires_at"])
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        return expires.timestamp()
    except (KeyError, TypeError, ValueError):
        return received + NO_EXPIRY_GIVE_UP_SECONDS


def work_once(lark: lv.LarkClient) -> bool:
    """Post the next due alert, if any. Returns False when nothing was due."""
    now = time.time()
    rows = _db(
        "SELECT alert_id, event, attempts, received FROM alerts"
        " WHERE state = 'pending' AND next_try <= ? ORDER BY next_try LIMIT 1",
        (now,),
    )
    if not rows:
        _db("DELETE FROM alerts WHERE state != 'pending' AND updated < ?", (now - KEEP_SECONDS,))
        return False
    alert_id, raw, attempts, received = rows[0]
    event = json.loads(raw)
    clip = event["evidence_clip"]
    started = time.monotonic()
    try:
        message_id = post_clip(
            lark, clip["url"], fmt=clip.get("format") or "mp4", caption=caption_for(event)
        )
    except Exception as exc:
        attempts += 1
        error = f"{type(exc).__name__}: {exc}"[:500]
        if time.time() >= _give_up_at(event, received):
            _db(
                "UPDATE alerts SET state = 'failed', attempts = ?, error = ?, updated = ? WHERE alert_id = ?",
                (attempts, error, time.time(), alert_id),
            )
            log.error("alert %s failed: gave up after %d attempts, clip link expired: %s",
                      alert_id, attempts, error)
        else:
            delay = min(30 * 2 ** (attempts - 1), 600)
            _db(
                "UPDATE alerts SET attempts = ?, error = ?, next_try = ?, updated = ? WHERE alert_id = ?",
                (attempts, error, time.time() + delay, time.time(), alert_id),
            )
            log.warning("alert %s attempt %d failed, retrying in %ds: %s",
                        alert_id, attempts, delay, error)
        return True
    _db(
        "UPDATE alerts SET state = 'posted', attempts = ?, error = NULL, updated = ? WHERE alert_id = ?",
        (attempts + 1, time.time(), alert_id),
    )
    log.info("alert %s posted in %.1fs as Lark message %s", alert_id, time.monotonic() - started, message_id)
    return True


def worker(lark: lv.LarkClient) -> None:
    while True:
        try:
            busy = work_once(lark)
        except Exception:
            log.exception("worker error")  # e.g. a locked or full disk; try again shortly
            busy = False
        if not busy:
            _WAKE.wait(timeout=5)
            _WAKE.clear()


def health() -> Dict[str, Any]:
    (pending, failed, last), = _db(
        "SELECT SUM(state = 'pending'), SUM(state = 'failed'),"
        " MAX(CASE WHEN state = 'posted' THEN updated END) FROM alerts"
    )
    return {
        "queued": pending or 0,
        "failed_last_24h": failed or 0,
        "last_posted_at": datetime.fromtimestamp(last, timezone.utc).isoformat() if last else None,
    }


def _lark() -> lv.LarkClient:
    if not (LARK_APP_ID and LARK_APP_SECRET):
        sys.exit("error: set LARK_APP_ID and LARK_APP_SECRET")
    return lv.LarkClient(LARK_APP_ID, LARK_APP_SECRET, LARK_DOMAIN)


def post_clip(
    lark: lv.LarkClient,
    clip_url: str,
    fmt: str = "mp4",
    caption: str = "",
    receive_id: str = "",
    receive_id_type: str = "chat_id",
) -> str:
    """Download one evidence clip and post it into Lark so it renders inline.

    mp4 -> msg_type "media" (playable, needs a cover frame). gif -> msg_type
    "image" (Lark animates GIFs in place). Returns the Lark message id.
    """
    receive_id = receive_id or LARK_CHAT_ID
    if not receive_id:
        sys.exit("error: set LARK_CHAT_ID (run `./lark_video.py chats` to find it)")

    tmp = Path(tempfile.mkdtemp(prefix="ambient-clip-"))
    try:
        suffix = ".gif" if fmt == "gif" else ".mp4"
        clip = lv.download(clip_url, tmp, suffix=suffix)

        def send_caption() -> None:
            # Sent only after the download and uploads, so a retry rarely repeats it.
            if caption:
                lark.send(receive_id, receive_id_type, "text", {"text": caption})

        if fmt == "gif":
            # Straight through the image endpoint — no cover frame, no 30 MB video cap.
            image_key = lark.upload_image(clip, mime="image/gif")
            send_caption()
            return lark.send(receive_id, receive_id_type, "image", {"image_key": image_key})

        duration_ms, _, _ = lv.probe(clip)
        cover = lv.extract_cover(clip, tmp / "cover.jpg", duration_ms)
        image_key = lark.upload_image(cover)
        file_key = lark.upload_video(clip, duration_ms)
        send_caption()
        return lark.send(
            receive_id, receive_id_type, "media", {"file_key": file_key, "image_key": image_key}
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def caption_for(event: Dict[str, Any]) -> str:
    """One readable line: what fired, where, and a link back into Ambient."""
    parts = [
        p for p in (
            event.get("threat_signature"),
            event.get("severity"),
            event.get("site"),
            event.get("stream"),
        ) if p
    ]
    line = " · ".join(parts) or f"Alert {event.get('id')}"
    link = event.get("link")
    return f"{line}\n{link}" if link else line


class Handler(BaseHTTPRequestHandler):
    server_version = "ambient-lark-bridge"

    def _reply(self, status: int, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler's naming
        if self.path.rstrip("/") != "/healthz":
            return self._reply(404, {"error": "not found"})
        alive = getattr(self.server, "worker", None) is not None and self.server.worker.is_alive()  # type: ignore[attr-defined]
        return self._reply(200 if alive else 503, {"worker_alive": alive, **health()})

    def do_POST(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler's naming
        if self.path.rstrip("/") not in ("/webhook", ""):
            return self._reply(404, {"error": "not found"})

        # compare_digest, not ==, so a wrong secret can't be guessed by timing.
        presented = self.headers.get("x-ambient-webhook-key", "")
        if not AMBIENT_WEBHOOK_SECRET or not hmac.compare_digest(presented, AMBIENT_WEBHOOK_SECRET):
            return self._reply(401, {"error": "bad or missing x-ambient-webhook-key"})

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._reply(400, {"error": "bad Content-Length"})
        if length > MAX_BODY_BYTES:
            return self._reply(413, {"error": f"body over {MAX_BODY_BYTES} bytes"})
        try:
            body = json.loads(self.rfile.read(length))
        except ValueError:
            return self._reply(400, {"error": "body is not JSON"})
        if not isinstance(body, dict):
            return self._reply(400, {"error": "body is not a JSON object"})

        # Queue now and answer: posting a clip takes longer than a webhook sender waits.
        # A queue write that fails answers 5xx, so Ambient sends the delivery again.
        try:
            counts = enqueue(body)
        except sqlite3.Error as exc:
            log.error("delivery %s not queued: %s", body.get("id"), exc)
            return self._reply(503, {"error": "queue unavailable"})
        return self._reply(202, counts)

    def log_message(self, fmt: str, *args: Any) -> None:
        if self.path.rstrip("/") != "/healthz":  # health probes every few seconds are noise
            log.info("%s %s", self.address_string(), fmt % args)


def serve() -> int:
    if not AMBIENT_WEBHOOK_SECRET:
        sys.exit("error: set AMBIENT_WEBHOOK_SECRET to the webhook's shared secret")
    if not LARK_CHAT_ID:
        sys.exit("error: set LARK_CHAT_ID (run `./lark_video.py chats` to find it)")
    open_db(QUEUE_DB)
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    httpd.worker = threading.Thread(target=worker, args=(_lark(),), daemon=True)  # type: ignore[attr-defined]
    httpd.worker.start()  # type: ignore[attr-defined]
    log.info("listening on :%d/webhook -> Lark chat %s, queue %s (%s)",
             PORT, LARK_CHAT_ID, QUEUE_DB, health())
    httpd.serve_forever()
    return 0


def demo(url: Optional[str] = None) -> int:
    """Post one clip URL to Lark — the whole path, without running the server."""
    clip_url = url or SAMPLE_CLIP_URL
    if not clip_url:
        sys.exit("usage: ./ambient_webhook.py demo <clip-url>   (or set SAMPLE_CLIP_URL)")
    fmt = "gif" if clip_url.split("?", 1)[0].lower().endswith(".gif") else "mp4"
    message_id = post_clip(_lark(), clip_url, fmt=fmt, caption="Ambient evidence clip (sample)")
    print(f"sent {fmt} as message {message_id}")
    return 0


def main(argv: Optional[list] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    argv = sys.argv[1:] if argv is None else argv
    command = argv[0] if argv else "demo"
    if command == "serve":
        return serve()
    if command == "demo":
        return demo(argv[1] if len(argv) > 1 else None)
    sys.exit(f"usage: {sys.argv[0]} [serve|demo <clip-url>]")


if __name__ == "__main__":
    raise SystemExit(main())
