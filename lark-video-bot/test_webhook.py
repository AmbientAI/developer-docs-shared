"""Run with: python3 test_webhook.py   (no Lark app, network or ffmpeg needed)"""
import copy
import json
from pathlib import Path

import ambient_webhook as aw

posts = []
aw.post_clip = lambda lark, url, **kw: posts.append((url, kw["fmt"], kw["caption"]))
body = json.loads(Path(__file__).with_name("sample_payload.json").read_text())

assert aw.handle_delivery(None, body) == (1, 0)
assert posts[0][1] == "mp4" and "Tailgating" in posts[0][2]

# The same alert delivered again (a retry or an update) is not posted twice,
# even when the clip comes back under a different signed URL.
assert aw.handle_delivery(None, body) == (0, 1)
resigned = copy.deepcopy(body)
resigned["events"][0]["evidence_clip"]["url"] += "?Signature=other"
assert aw.handle_delivery(None, resigned) == (0, 1)

# ...but only for SEEN_TTL_SECONDS; after that the id is forgotten.
aw._SEEN[12345] -= aw.SEEN_TTL_SECONDS + 1
assert aw.handle_delivery(None, body) == (1, 0)

# A resolved or reopened alert is never posted, even if its id has been forgotten.
for status in ("resolved", "resolved_uncategorized", "reopened", None):
    done = copy.deepcopy(body)
    done["events"][0].update(id=777, status=status)
    assert aw.handle_delivery(None, done) == (0, 1)

# A delivery without a clip is skipped and does not block the later one that has it.
early = copy.deepcopy(body)
early["events"][0].update(id=999, evidence_clip=None)
assert aw.handle_delivery(None, early) == (0, 1)
early["events"][0]["evidence_clip"] = body["events"][0]["evidence_clip"]
assert aw.handle_delivery(None, early) == (1, 0)

# A post that fails is tried again, and succeeds if a later attempt works.
aw.time.sleep = lambda s: None
calls = []
def flaky(lark, url, **kw):
    calls.append(url)
    if len(calls) == 1:
        raise RuntimeError("lark hiccup")
aw.post_clip = flaky
retried = copy.deepcopy(body)
retried["events"][0]["id"] = 555
assert aw.handle_delivery(None, retried) == (1, 0) and len(calls) == 2

# After POST_ATTEMPTS failures it gives up and forgets the id, so the next delivery tries again.
calls.clear()
def boom(*a, **kw):
    calls.append(1)
    raise RuntimeError("lark down")
aw.post_clip = boom
late = copy.deepcopy(body)
late["events"][0]["id"] = 1000
try:
    aw.handle_delivery(None, late)
    raise AssertionError("expected the failure to propagate")
except RuntimeError:
    pass
assert 1000 not in aw._SEEN and len(calls) == aw.POST_ATTEMPTS

assert len(posts) == 3
print("ok")
