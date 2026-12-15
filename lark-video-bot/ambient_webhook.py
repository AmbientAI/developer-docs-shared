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
clip each time. An alert is posted the first time it arrives with a clip; deliveries
without a clip are skipped, and repeats of a posted alert id are ignored for
SEEN_TTL_SECONDS. mp4 goes through Lark's video path (inline player) and gif through the
image path (Lark animates GIFs in place).

Run:
    ./ambient_webhook.py serve          # POST /webhook on $PORT (default 8080)
    ./ambient_webhook.py demo <url>     # post one clip URL, no server needed

Put this behind TLS and your own reverse proxy; http.server keeps the sample readable
and is not a production front end.
"""
from __future__ import annotations

import hmac
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import lark_video as lv

# --- configuration (all via env; nothing secret is hard-coded) ---------------
LARK_APP_ID = os.environ.get("LARK_APP_ID", "")
LARK_APP_SECRET = os.environ.get("LARK_APP_SECRET", "")
LARK_DOMAIN = os.environ.get("LARK_DOMAIN", lv.DEFAULT_DOMAIN)
LARK_CHAT_ID = os.environ.get("LARK_CHAT_ID", "")           # oc_... target chat
AMBIENT_WEBHOOK_SECRET = os.environ.get("AMBIENT_WEBHOOK_SECRET", "")
PORT = int(os.environ.get("PORT", "8080"))

# A signed URL expires; replace it when the demo stops working.
SAMPLE_CLIP_URL = os.environ.get("SAMPLE_CLIP_URL", "")

# Alert ids already posted -> when. Keyed on the id alone, because the same clip can
# arrive under a different signed URL.
# shortcut: in memory, so a restart re-posts; use Redis or a table if duplicates matter.
SEEN_TTL_SECONDS = 600
POST_ATTEMPTS = 3  # tries per clip before giving up
_SEEN: Dict[Any, float] = {}
_SEEN_LOCK = threading.Lock()


def _claim(key: Any) -> bool:
    """True the first time ``key`` is seen within SEEN_TTL_SECONDS."""
    now = time.monotonic()
    with _SEEN_LOCK:
        for old in [k for k, at in _SEEN.items() if now - at > SEEN_TTL_SECONDS]:
            del _SEEN[old]
        if key in _SEEN:
            return False
        _SEEN[key] = now
        return True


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


def handle_delivery(lark: lv.LarkClient, body: Dict[str, Any]) -> Tuple[int, int]:
    """Post every event in one delivery that carries a clip. Returns (posted, skipped)."""
    posted = skipped = 0
    for event in body.get("events") or []:
        if event.get("status") != "raised":
            # Webhooks also arrive when an alert is resolved or reopened; those are not posted.
            skipped += 1
            continue
        clip = event.get("evidence_clip") or {}
        url = clip.get("url")
        if not url:
            # No clip on this delivery; a later one for the same alert may carry it.
            skipped += 1
            continue
        key = event.get("id") or url
        # Claimed before posting, so a retry that lands mid-upload is skipped.
        if not _claim(key):
            skipped += 1
            continue
        try:
            for attempt in range(1, POST_ATTEMPTS + 1):
                try:
                    post_clip(
                        lark, url, fmt=clip.get("format") or "mp4", caption=caption_for(event),
                    )
                    break
                except Exception as exc:
                    if attempt == POST_ATTEMPTS:
                        raise
                    print(f"alert {key}: attempt {attempt} failed ({exc}); retrying", file=sys.stderr)
                    time.sleep(2 * attempt)
        except BaseException:
            _SEEN.pop(key, None)  # let the next delivery of this alert try again
            raise
        posted += 1
    return posted, skipped


class Handler(BaseHTTPRequestHandler):
    server_version = "ambient-lark-bridge"

    def _reply(self, status: int, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler's naming
        if self.path.rstrip("/") not in ("/webhook", ""):
            return self._reply(404, {"error": "not found"})

        # compare_digest, not ==, so a wrong secret can't be guessed by timing.
        presented = self.headers.get("x-ambient-webhook-key", "")
        if not AMBIENT_WEBHOOK_SECRET or not hmac.compare_digest(presented, AMBIENT_WEBHOOK_SECRET):
            return self._reply(401, {"error": "bad or missing x-ambient-webhook-key"})

        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        except ValueError:
            return self._reply(400, {"error": "body is not JSON"})
        if not isinstance(body, dict):
            return self._reply(400, {"error": "body is not a JSON object"})

        # A clip takes several seconds to download and upload, longer than a webhook
        # sender waits, so acknowledge now and post in the background.
        # shortcut: a post that fails POST_ATTEMPTS times is only logged (traceback on
        # stderr); put a queue between this handler and the posting if every clip must land.
        threading.Thread(
            target=handle_delivery, args=(self.server.lark, body), daemon=True,  # type: ignore[attr-defined]
        ).start()
        return self._reply(202, {"accepted": len(body.get("events") or [])})

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write(f"{self.address_string()} {fmt % args}\n")


def serve() -> int:
    if not AMBIENT_WEBHOOK_SECRET:
        sys.exit("error: set AMBIENT_WEBHOOK_SECRET to the webhook's shared secret")
    if not LARK_CHAT_ID:
        sys.exit("error: set LARK_CHAT_ID (run `./lark_video.py chats` to find it)")
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    httpd.lark = _lark()  # type: ignore[attr-defined]
    print(f"listening on :{PORT}/webhook -> Lark chat {LARK_CHAT_ID}")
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
    argv = sys.argv[1:] if argv is None else argv
    command = argv[0] if argv else "demo"
    if command == "serve":
        return serve()
    if command == "demo":
        return demo(argv[1] if len(argv) > 1 else None)
    sys.exit(f"usage: {sys.argv[0]} [serve|demo <clip-url>]")


if __name__ == "__main__":
    raise SystemExit(main())
