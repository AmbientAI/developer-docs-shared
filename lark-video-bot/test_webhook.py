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

# The same alert delivered again (a retry or a status update) is not posted twice.
assert aw.handle_delivery(None, body) == (0, 1)

# The first delivery of an alert usually has no clip yet: skipped, not an error.
early = copy.deepcopy(body)
early["events"][0].update(id=999, evidence_clip=None)
assert aw.handle_delivery(None, early) == (0, 1)

# A post that fails is not remembered, so the next delivery tries again.
def boom(*a, **kw):
    raise RuntimeError("lark down")
aw.post_clip = boom
late = copy.deepcopy(body)
late["events"][0]["id"] = 1000
try:
    aw.handle_delivery(None, late)
    raise AssertionError("expected the failure to propagate")
except RuntimeError:
    pass
assert (1000, late["events"][0]["evidence_clip"]["url"]) not in aw._SEEN

assert len(posts) == 1
print("ok")
