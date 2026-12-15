"""Run with: python3 test_webhook.py   (no Lark app, network or ffmpeg needed)"""
import copy
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ambient_webhook as aw

db_path = os.path.join(tempfile.mkdtemp(), "queue.sqlite3")
aw.open_db(db_path)
posts = []
aw.post_clip = lambda lark, url, **kw: posts.append((url, kw["fmt"], kw["caption"]))
body = json.loads(Path(__file__).with_name("sample_payload.json").read_text())


def alert(alert_id, **changes):
    b = copy.deepcopy(body)
    b["events"][0].update(id=alert_id, **changes)
    return b


def drain():
    while aw.work_once(None):
        pass


# A raised alert with a clip is queued, then posted by the worker.
assert aw.enqueue(body) == {"queued": 1, "skipped": 0}
drain()
assert len(posts) == 1 and posts[0][1] == "mp4" and "Tailgating" in posts[0][2]

# The same alert again (a retry or an update) is not posted twice,
# even when the clip comes back under a different signed URL...
assert aw.enqueue(body) == {"queued": 0, "skipped": 1}
resigned = copy.deepcopy(body)
resigned["events"][0]["evidence_clip"]["url"] += "?Signature=other"
assert aw.enqueue(resigned) == {"queued": 0, "skipped": 1}

# ...and not after a restart either: the queue is a file.
aw.open_db(db_path)
assert aw.enqueue(body) == {"queued": 0, "skipped": 1}

# Two deliveries before the worker runs are still one post.
aw.enqueue(alert(2))
aw.enqueue(alert(2))
drain()
assert len(posts) == 2

# Resolved and reopened alerts are never posted.
for status in ("resolved", "resolved_uncategorized", "reopened", None):
    assert aw.enqueue(alert(777, status=status)) == {"queued": 0, "skipped": 1}

# A delivery without a clip is skipped and does not block the later one that has it.
assert aw.enqueue(alert(999, evidence_clip=None)) == {"queued": 0, "skipped": 1}
assert aw.enqueue(alert(999)) == {"queued": 1, "skipped": 0}
drain()
assert len(posts) == 3

# A failed post is retried later with backoff, using the freshest clip link.
calls = []
def flaky(lark, url, **kw):
    calls.append(url)
    if len(calls) == 1:
        raise RuntimeError("lark hiccup")
aw.post_clip = flaky
aw.enqueue(alert(555))
assert aw.work_once(None) and len(calls) == 1
assert not aw.work_once(None)  # not due yet
newer = alert(555)
newer["events"][0]["evidence_clip"]["url"] += "?fresh=1"
aw.enqueue(newer)
aw._db("UPDATE alerts SET next_try = 0 WHERE alert_id = '555'")
drain()
assert calls == [body["events"][0]["evidence_clip"]["url"], newer["events"][0]["evidence_clip"]["url"]]
assert aw._db("SELECT state, attempts FROM alerts WHERE alert_id = '555'") == [("posted", 2)]

# Once the clip link has expired it gives up, and /healthz reports it.
def boom(*a, **kw):
    raise RuntimeError("lark down")
aw.post_clip = boom
expired = alert(1000)
expired["events"][0]["evidence_clip"]["expires_at"] = (
    datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
aw.enqueue(expired)
drain()
assert aw._db("SELECT state FROM alerts WHERE alert_id = '1000'") == [("failed",)]
h = aw.health()
assert h["queued"] == 0 and h["failed_last_24h"] == 1 and h["last_posted_at"]

# A failed alert delivered again gets a fresh try.
aw.post_clip = lambda lark, url, **kw: posts.append(url)
assert aw.enqueue(alert(1000)) == {"queued": 1, "skipped": 0}
drain()
assert aw._db("SELECT state FROM alerts WHERE alert_id = '1000'") == [("posted",)]

# Remembered alerts are dropped after KEEP_SECONDS.
aw._db("UPDATE alerts SET updated = updated - ?", (aw.KEEP_SECONDS + 1,))
assert not aw.work_once(None)
assert aw._db("SELECT COUNT(*) FROM alerts") == [(0,)]

print("ok")
