# IRAQ-NEWS

Telegram news bot for three topics only: Iraq, wars/conflicts, and football. It reads RSS feeds, filters headlines, prepares Arabic first and English second, and publishes to a Telegram channel. It avoids reposting items using a local sent-ID file.

## Features

- RSS polling every 5 minutes by default.
- Only Iraq, wars/conflicts, and football categories.
- Arabic section first, English section second (best-effort automatic translation).
- Includes the original publisher/feed name, publication time, and source link.
- Sends a feed image when one is present; otherwise sends a text post.
- Deduplicates items in `sent_ids.txt`.
- Limits each cycle to 8 posts to avoid flooding the channel.
- No fabricated headlines, links, images, or videos. RSS feeds generally provide images; video is not downloaded or re-uploaded.

## 1. Telegram setup

1. Create a bot using [@BotFather](https://t.me/BotFather) and copy its token.
2. Add the bot to your Telegram channel as an administrator.
3. Give it permission to post messages.
4. Set `CHANNEL_ID` to the channel username (for example `@YourChannelUsername`) or the numeric ID of a private channel.

Never publish your bot token or commit a real `.env` file.

## 2. Deploy on Railway

1. Open Railway and create a new project.
2. Choose **Deploy from GitHub Repo** and select `mohmedcr7k-design/IRAQ-NEWS`.
3. Railway detects the included Dockerfile.
4. In the service's **Variables** section, add:
   - `BOT_TOKEN`
   - `CHANNEL_ID`
5. Deploy. Check the deployment logs for `IRAQ-NEWS started`.

The included `railway.json` configures restart-on-failure. This is a worker service; it does not expose a website or HTTP port.

## 3. Local run

Python 3.11+ is recommended.

```bash
pip install -r requirements.txt
cp .env.example .env
# Set BOT_TOKEN and CHANNEL_ID in your environment (do not commit secrets).
python main.py
```

## Configuration

Edit `sources.yaml` to add/remove RSS feeds and adjust category keywords. Environment variables:

| Variable | Default | Purpose |
|---|---:|---|
| `POLL_SECONDS` | `300` | Time between RSS checks |
| `MAX_POSTS_PER_CYCLE` | `8` | Maximum posts per cycle |
| `MAX_AGE_HOURS` | `24` | Ignore older articles |
| `DB_PATH` | `sent_ids.txt` | Local deduplication history |
| `SOURCES_FILE` | `sources.yaml` | Feed/filter configuration |
| `LOG_LEVEL` | `INFO` | Log verbosity |

## Important limitations

- RSS feed availability and speed depend on the publishers and Google News RSS.
- Translation uses Google's public web translation endpoint without an API key. It is best-effort and may occasionally fail or change; if it fails, the original text is retained.
- RSS feeds may not expose images or videos. The bot only uses media URLs provided by the feed and does not invent media.
- Railway's local filesystem may be ephemeral depending on service configuration. For stronger deduplication across restarts/redeploys, attach persistent storage or move sent IDs to a database.
- Keyword filtering is intentionally simple; review `sources.yaml` to reduce irrelevant matches.
- This bot does not guarantee breaking-news coverage or verify claims independently. Check the linked publisher before treating a report as confirmed.

## Files

- `main.py` — bot and RSS processing.
- `sources.yaml` — feed list and category keywords.
- `requirements.txt` — Python dependencies.
- `Dockerfile` — Railway container build.
- `railway.json` — Railway deployment settings.
- `.env.example` — required environment variable template (no real secrets).
