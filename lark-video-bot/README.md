# Ambient alerts in Lark, with the video playing inline

When Ambient raises an alert, this small service posts it into a Lark chat with the
evidence clip as a **playable video in the chat** — no click-through to a browser.

```
Ambient alert  ──webhook──▶  this service  ──▶  Lark chat
                             (downloads the clip, uploads it to Lark)
```

Why a service is needed at all: Lark only shows a video player for a video that was
uploaded to Lark. A link to an mp4 stays a link. So something has to download the clip
from Ambient and upload it to Lark, and that is all this does.

## What you need

- A Lark (or Feishu) custom app with a bot — 5 minutes, steps below.
- Alert webhooks enabled for your Ambient account — ask your Ambient contact.
- Somewhere to run one small container that Ambient can reach over **public HTTPS**.

## Set it up

### 1. Create the Lark bot

In the [Lark Developer Console](https://open.larksuite.com/app), create a custom app, then:

1. **Features > Bot** — enable it.
2. **Permissions & Scopes** — add `im:message:send_as_bot`, `im:resource` and
   `im:chat:readonly`.
3. **Version Management & Release** — create a version and publish it. Scope changes
   do nothing until a version is released.
4. In the Lark group that should receive alerts: **Settings > Bots > Add Bot**.

### 2. Fill in `.env`

```bash
cp .env.example .env
```

| Variable | Where it comes from |
|---|---|
| `LARK_APP_ID`, `LARK_APP_SECRET` | Developer Console > your app > Credentials & Basic Info |
| `LARK_CHAT_ID` | Run the command below and copy the `oc_...` id of your group |
| `AMBIENT_WEBHOOK_SECRET` | You choose it: `openssl rand -base64 32` |

Keep these in your secret manager in production; `.env` is for getting started.

```bash
docker compose build
docker compose run --rm ambient-lark python lark_video.py chats
```

### 3. Check that a video reaches your chat

Before involving Ambient at all, post any mp4 to prove the Lark side works:

```bash
docker compose run --rm ambient-lark \
  python ambient_webhook.py demo https://example.com/any-direct-link.mp4
```

A playable video should appear in the chat. If it does not, see [Troubleshooting](#troubleshooting).

### 4. Run the receiver

```bash
docker compose up -d
```

It listens for `POST /webhook` on port 8080. Put it behind your own HTTPS endpoint
(load balancer, API gateway, reverse proxy) — the container itself speaks plain HTTP.

- **Run exactly one copy.** Pending alerts and the list of posted alerts live in a small
  database on the `queue` volume, which one container owns.
- **Keep the volume.** It is what lets a restart carry on without losing or repeating
  alerts. `docker compose down` keeps it; `docker compose down -v` deletes it.
- **Health check:** `GET /healthz` answers `200` with the queue's state, or `503` if the
  posting worker has stopped. Point your load balancer or monitoring at it.

To test it end to end without Ambient, edit `evidence_clip.url` in
`sample_payload.json` to any direct mp4 link and send it:

```bash
curl -i http://localhost:8080/webhook \
  -H "x-ambient-webhook-key: $AMBIENT_WEBHOOK_SECRET" \
  -H "Content-Type: application/json" \
  -d @sample_payload.json
```

You get `202` straight away and the video appears in Lark a few seconds later. Each step
is logged, one line per alert: `docker compose logs -f`.

### 5. Point Ambient at it

Give your Ambient contact two things, or use them with the webhook setup instructions
Ambient has shared with you:

- the public URL of the receiver, ending in `/webhook`
- the header name `x-ambient-webhook-key` and the value of `AMBIENT_WEBHOOK_SECRET`

Ask for the webhook to be **filtered** to the alerts you want in the chat, for example by
threat type, site or severity. An unfiltered webhook sends every alert on your account,
which can be tens of thousands a day.

That's it. The next alert shows up in your chat.

## What to expect

- **Each alert is posted once, with its video.** Ambient can deliver the same alert
  several times (retries, updates), with or without the clip. The service posts an
  alert the first time it arrives with a clip, skips deliveries that have no clip, and
  ignores repeats of that alert for the next 24 hours, across restarts.
- **Only new alerts are posted.** Ambient also sends a webhook when an alert is resolved
  or reopened; the service ignores those, whenever they arrive.
- **Each alert is two messages**: a text line (threat, severity, site, camera, link back
  to Ambient) followed by the video. Lark video messages cannot carry a caption.
- **Clips over 30 MB** (Lark's upload limit) are posted as a still frame plus a link.
  This is only a fail-safe: no Ambient clip to date has been over this limit.
- **GIF clips** are posted as animated images.
- **If Lark or the network fails**, the alert stays queued and is retried with growing
  gaps (30 seconds up to 10 minutes) until the clip link expires. Only then does the
  service give up; it logs the alert and counts it in `/healthz`.
- **Disk use stays small.** Clips are downloaded to a temporary folder, uploaded to Lark
  and deleted straight away. The queue database keeps about one day of alerts (a few KB
  each) and removes older ones itself.
- **Lark storage.** Every clip is uploaded to your Lark tenant, so it counts against your
  Lark storage.

## Limits of this sample

It is a starting point that you own and run, kept short enough to read in one sitting.

- If the service is stopped in the middle of a post, that alert is posted again when it
  starts, so the chat can show it twice. This is unlikely.
- Posted alerts are remembered for 24 hours. An alert that is still unresolved and
  delivered again after that is posted again. This is unlikely.
- One chat for every alert. To route by site or threat, pass a different `receive_id` to
  `post_clip` in `work_once` (`ambient_webhook.py`); the event fields are listed at the
  top of that file.

## Troubleshooting

| What you see | Fix |
|---|---|
| `401` from the receiver | The `x-ambient-webhook-key` header does not equal `AMBIENT_WEBHOOK_SECRET`. Check the header name and value given to Ambient. |
| `Lark API error ... permission / scope` | Add the three scopes from step 1, then **publish a new app version**. |
| `Lark API error ... not in chat` | Add the bot to the group (step 1.4). |
| `chats` prints nothing | The bot is not in any group yet. |
| `returned 'text/html', not a video` | The URL is a web page, not a direct link to an mp4. |
| Alerts arrive without a video | Your webhook may not include evidence clips. Ask your Ambient contact. |
| `/healthz` shows `queued` growing | Posts are failing; the log says why, one line per attempt. |
| `/healthz` answers `503` | The posting worker stopped; restart the container and check the log. |
| Using Feishu (China) | Set `LARK_DOMAIN=https://open.feishu.cn` in `.env`. |

Logs: `docker compose logs -f`. Each alert logs `queued`, `skipped` (with the reason),
`posted`, `attempt N failed` or `failed: gave up`.

## Running without Docker

Needs Python 3.9+ (with SQLite 3.35+, which any current OS ships) and `ffmpeg` on the
PATH. The queue is written to `queue.sqlite3` in the current folder; set `QUEUE_DB` to
move it.

```bash
pip3 install -r requirements.txt
set -a; source .env; set +a
python3 test_webhook.py          # self-check, needs no Lark app or network
./ambient_webhook.py serve
```

`lark_video.py` also works on its own for posting any mp4 to a chat or a person:
`./lark_video.py send <url-or-file> --chat-id oc_...` (`--help` lists the options).

## Files

| File | What it is |
|---|---|
| `ambient_webhook.py` | The receiver. The fields it reads are listed at the top. |
| `lark_video.py` | Uploads a video to Lark and sends it. Also a command-line tool. |
| `sample_payload.json` | A trimmed example webhook body, for testing with `curl`. |
| `test_webhook.py` | Self-check for the queue: skipping, de-duplication, retries, clean-up. |
| `Dockerfile`, `docker-compose.yml` | The container and how to run it with its queue volume. |
