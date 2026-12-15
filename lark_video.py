#!/usr/bin/env python3
"""Post an mp4 into a Lark chat so it renders as an inline, playable video.

Lark only shows a player for messages of type ``media``, whose content is a
``file_key`` (the uploaded video bytes) plus an ``image_key`` (the cover frame).
A bare URL never unfurls into a player, so this tool downloads the video,
pulls a cover frame out of it with ffmpeg, uploads both, and sends the message.

Docs:
  tenant token  POST /open-apis/auth/v3/tenant_access_token/internal
  upload video  POST /open-apis/im/v1/files      (file_type=mp4, max 30 MB)
  upload cover  POST /open-apis/im/v1/images     (image_type=message, max 10 MB)
  send message  POST /open-apis/im/v1/messages   (msg_type=media)
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import requests

DEFAULT_DOMAIN = "https://open.larksuite.com"  # Feishu (China): https://open.feishu.cn
IM_FILE_MAX_BYTES = 30 * 1024 * 1024
IM_IMAGE_MAX_BYTES = 10 * 1024 * 1024
DOWNLOAD_HARD_CAP_BYTES = 2 * 1024 * 1024 * 1024


class LarkError(RuntimeError):
    """A non-zero ``code`` came back from the Lark API."""

    def __init__(self, code: int, msg: str, hint: str = "") -> None:
        self.code = code
        self.msg = msg
        super().__init__(f"Lark API error {code}: {msg}{(' — ' + hint) if hint else ''}")


def _hint_for(code: int, msg: str) -> str:
    lowered = msg.lower()
    if code in (99991663, 99991664, 99991661):
        return "check LARK_APP_ID / LARK_APP_SECRET, and that the app is published"
    if "not in" in lowered and "chat" in lowered:
        return "add the bot to that chat first (Lark chat > Settings > Bots > Add)"
    if "permission" in lowered or "scope" in lowered or code == 99991672:
        return (
            "grant the app im:message:send_as_bot, im:resource and im:chat:readonly "
            "in the Developer Console, then re-publish the app version"
        )
    return ""


class LarkClient:
    def __init__(self, app_id: str, app_secret: str, domain: str = DEFAULT_DOMAIN) -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self.domain = domain.rstrip("/")
        self._token: Optional[str] = None
        self._token_expires_at = 0.0
        self._session = requests.Session()

    # -- plumbing ---------------------------------------------------------

    def _url(self, path: str) -> str:
        return f"{self.domain}/open-apis{path}"

    @staticmethod
    def _unwrap(resp: requests.Response) -> Dict[str, Any]:
        try:
            body = resp.json()
        except ValueError:
            resp.raise_for_status()
            raise LarkError(-1, f"non-JSON response from {resp.url}: {resp.text[:200]!r}")
        code = body.get("code", -1)
        if code != 0:
            msg = body.get("msg", "unknown error")
            raise LarkError(code, msg, _hint_for(code, msg))
        return body

    @property
    def token(self) -> str:
        if self._token and time.time() < self._token_expires_at:
            return self._token
        resp = self._session.post(
            self._url("/auth/v3/tenant_access_token/internal"),
            json={"app_id": self.app_id, "app_secret": self.app_secret},
            timeout=30,
        )
        body = self._unwrap(resp)
        self._token = body["tenant_access_token"]
        # Refresh a little early; Lark gives ~7200s.
        self._token_expires_at = time.time() + max(60, int(body.get("expire", 7200)) - 120)
        return self._token

    def _auth_headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    # -- API calls --------------------------------------------------------

    def upload_video(self, path: Path, duration_ms: Optional[int]) -> str:
        size = path.stat().st_size
        if size > IM_FILE_MAX_BYTES:
            raise ValueError(
                f"{path.name} is {human(size)}; Lark's im/v1/files cap is "
                f"{human(IM_FILE_MAX_BYTES)}"
            )
        form: Dict[str, Any] = {
            "file_type": (None, "mp4"),
            "file_name": (None, path.name),
            "file": (path.name, path.open("rb"), "video/mp4"),
        }
        if duration_ms:
            form["duration"] = (None, str(int(duration_ms)))
        try:
            resp = self._session.post(
                self._url("/im/v1/files"),
                headers=self._auth_headers(),
                files=form,
                timeout=600,
            )
        finally:
            form["file"][1].close()
        return self._unwrap(resp)["data"]["file_key"]

    def upload_image(self, path: Path, mime: str = "image/jpeg") -> str:
        size = path.stat().st_size
        if size > IM_IMAGE_MAX_BYTES:
            raise ValueError(
                f"cover {path.name} is {human(size)}; Lark's im/v1/images cap is "
                f"{human(IM_IMAGE_MAX_BYTES)}"
            )
        with path.open("rb") as fh:
            resp = self._session.post(
                self._url("/im/v1/images"),
                headers=self._auth_headers(),
                files={
                    "image_type": (None, "message"),
                    "image": (path.name, fh, mime),
                },
                timeout=300,
            )
        return self._unwrap(resp)["data"]["image_key"]

    def send(self, receive_id: str, receive_id_type: str, msg_type: str, content: Dict[str, Any]) -> str:
        resp = self._session.post(
            self._url("/im/v1/messages"),
            headers={**self._auth_headers(), "Content-Type": "application/json; charset=utf-8"},
            params={"receive_id_type": receive_id_type},
            json={
                "receive_id": receive_id,
                "msg_type": msg_type,
                # Lark wants `content` as a JSON *string*, not a nested object.
                "content": json.dumps(content, ensure_ascii=False),
            },
            timeout=60,
        )
        return self._unwrap(resp)["data"]["message_id"]

    def list_chats(self) -> list:
        items, page_token = [], None
        while True:
            params: Dict[str, Any] = {"page_size": 100}
            if page_token:
                params["page_token"] = page_token
            resp = self._session.get(
                self._url("/im/v1/chats"), headers=self._auth_headers(), params=params, timeout=60
            )
            data = self._unwrap(resp)["data"]
            items.extend(data.get("items", []))
            page_token = data.get("page_token")
            if not data.get("has_more"):
                return items


# -- media helpers --------------------------------------------------------


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} GB"


def require_tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        sys.exit(f"error: {name} not found on PATH (brew install ffmpeg)")
    return found


def probe(path: Path) -> Tuple[Optional[int], Optional[int], Optional[int]]:
    """Return (duration_ms, width, height); any element may be None."""
    out = subprocess.run(
        [
            require_tool("ffprobe"), "-v", "error", "-print_format", "json",
            "-show_format", "-show_streams", str(path),
        ],
        capture_output=True, text=True, check=False,
    )
    if out.returncode != 0:
        return None, None, None
    try:
        info = json.loads(out.stdout)
    except ValueError:
        return None, None, None
    duration_ms = None
    raw = info.get("format", {}).get("duration")
    if raw:
        try:
            duration_ms = int(float(raw) * 1000)
        except ValueError:
            duration_ms = None
    width = height = None
    for stream in info.get("streams", []):
        if stream.get("codec_type") == "video":
            width, height = stream.get("width"), stream.get("height")
            break
    return duration_ms, width, height


def extract_cover(video: Path, dest: Path, duration_ms: Optional[int]) -> Path:
    """Grab one frame ~10% in (that dodges black intro frames) as a JPEG."""
    seek = 0.0
    if duration_ms:
        seek = max(0.0, min(duration_ms / 1000.0 * 0.1, duration_ms / 1000.0 - 0.1))
    subprocess.run(
        [
            require_tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{seek:.3f}", "-i", str(video),
            "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2", "-q:v", "3",
            str(dest),
        ],
        check=True,
    )
    if not dest.exists() or dest.stat().st_size == 0:
        raise RuntimeError(f"ffmpeg produced no cover frame for {video.name}")
    return dest


def download(
    url: str, dest_dir: Path, suffix: str = ".mp4", max_bytes: int = DOWNLOAD_HARD_CAP_BYTES
) -> Path:
    name = os.path.basename(url.split("?", 1)[0]) or f"clip{suffix}"
    if not name.lower().endswith(suffix):
        name += suffix
    dest = dest_dir / name
    with requests.get(url, stream=True, timeout=120) as resp:
        resp.raise_for_status()
        ctype = resp.headers.get("content-type", "")
        if ctype.startswith(("text/html", "application/json")):
            raise RuntimeError(
                f"{url} returned {ctype!r}, not a video — is it a share/landing page "
                "rather than a direct mp4 link?"
            )
        written = 0
        with dest.open("wb") as fh:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                written += len(chunk)
                if written > max_bytes:
                    raise RuntimeError(f"{url} exceeds the {human(max_bytes)} download cap")
                fh.write(chunk)
    if dest.stat().st_size == 0:
        raise RuntimeError(f"{url} downloaded as an empty file")
    return dest


# -- commands -------------------------------------------------------------


def client_from_env(args: argparse.Namespace) -> LarkClient:
    app_id = args.app_id or os.environ.get("LARK_APP_ID")
    app_secret = args.app_secret or os.environ.get("LARK_APP_SECRET")
    if not app_id or not app_secret:
        sys.exit(
            "error: set LARK_APP_ID and LARK_APP_SECRET (see .env.example), "
            "or pass --app-id/--app-secret"
        )
    domain = args.domain or os.environ.get("LARK_DOMAIN") or DEFAULT_DOMAIN
    return LarkClient(app_id, app_secret, domain)


def resolve_target(args: argparse.Namespace) -> Tuple[str, str]:
    for flag, id_type in (("chat_id", "chat_id"), ("open_id", "open_id"), ("email", "email")):
        value = getattr(args, flag, None)
        if value:
            return value, id_type
    sys.exit("error: pass exactly one of --chat-id / --open-id / --email")


def cmd_send(args: argparse.Namespace) -> int:
    lark = client_from_env(args)
    receive_id, receive_id_type = resolve_target(args)

    tmp = Path(tempfile.mkdtemp(prefix="lark-video-"))
    try:
        source = args.source
        if source.startswith(("http://", "https://")):
            print(f"↓ downloading {source}")
            video = download(source, tmp)
        else:
            video = Path(source).expanduser().resolve()
            if not video.is_file():
                sys.exit(f"error: {video} is not a file")
        size = video.stat().st_size
        duration_ms, width, height = probe(video)
        dims = f"{width}x{height}" if width and height else "unknown size"
        secs = f"{duration_ms / 1000:.1f}s" if duration_ms else "unknown duration"
        print(f"  {video.name}: {human(size)}, {dims}, {secs}")

        print("▣ extracting cover frame")
        cover = extract_cover(video, tmp / "cover.jpg", duration_ms)
        image_key = lark.upload_image(cover)
        print(f"  image_key {image_key}")

        if size > IM_FILE_MAX_BYTES:
            if args.no_fallback:
                sys.exit(
                    f"error: {human(size)} exceeds Lark's {human(IM_FILE_MAX_BYTES)} upload cap "
                    "and --no-fallback was set"
                )
            if not source.startswith(("http://", "https://")):
                sys.exit(
                    f"error: {human(size)} exceeds Lark's {human(IM_FILE_MAX_BYTES)} upload cap, "
                    "and a local file has no URL to fall back to"
                )
            print(
                f"! {human(size)} is over the {human(IM_FILE_MAX_BYTES)} cap — "
                "sending a cover image + link instead of an inline player"
            )
            paragraphs = []
            if args.caption:
                paragraphs.append([{"tag": "text", "text": args.caption}])
            paragraphs.append([{"tag": "img", "image_key": image_key}])
            paragraphs.append([{"tag": "a", "text": "▶ Open video", "href": source}])
            message_id = lark.send(
                receive_id, receive_id_type, "post",
                {"en_us": {"title": args.caption or "", "content": paragraphs}},
            )
            print(f"✓ sent link message {message_id}")
            return 0

        print("↑ uploading video")
        file_key = lark.upload_video(video, duration_ms)
        print(f"  file_key {file_key}")

        if args.caption:
            lark.send(receive_id, receive_id_type, "text", {"text": args.caption})
        message_id = lark.send(
            receive_id, receive_id_type, "media",
            {"file_key": file_key, "image_key": image_key},
        )
        print(f"✓ sent inline video {message_id}")
        return 0
    finally:
        if args.keep_temp:
            print(f"  temp files kept in {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)


def cmd_chats(args: argparse.Namespace) -> int:
    lark = client_from_env(args)
    chats = lark.list_chats()
    if not chats:
        print("No chats. Add the bot to a Lark group: chat > Settings > Bots > Add Bot.")
        return 0
    for chat in chats:
        print(f"{chat.get('chat_id')}\t{chat.get('name') or '(no name)'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lark_video.py", description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--app-id", help="defaults to $LARK_APP_ID")
    parser.add_argument("--app-secret", help="defaults to $LARK_APP_SECRET")
    parser.add_argument(
        "--domain",
        help=f"API base, defaults to $LARK_DOMAIN or {DEFAULT_DOMAIN} "
             "(use https://open.feishu.cn for Feishu)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    send = sub.add_parser("send", help="post an mp4 as an inline video")
    send.add_argument("source", help="direct mp4 URL, or a local .mp4 path")
    send.add_argument("--chat-id", help="group chat id (oc_...)")
    send.add_argument("--open-id", help="user open id (ou_...)")
    send.add_argument("--email", help="user email")
    send.add_argument("--caption", help="text line sent just before the video")
    send.add_argument(
        "--no-fallback", action="store_true",
        help="fail instead of sending a cover+link message when the file is over 30 MB",
    )
    send.add_argument("--keep-temp", action="store_true", help="leave the download and cover on disk")
    send.set_defaults(func=cmd_send)

    chats = sub.add_parser("chats", help="list chat ids the bot can see")
    chats.set_defaults(func=cmd_chats)
    return parser


def main(argv: Optional[list] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (LarkError, ValueError, RuntimeError, requests.RequestException) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        print(f"error: {exc.cmd[0]} failed with exit code {exc.returncode}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
