import os
import re
import time
import html
import logging
import hashlib
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlparse, parse_qs

import feedparser
import requests
import yaml
import trafilatura
from bs4 import BeautifulSoup

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("iraq-news")

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = os.environ["CHANNEL_ID"]
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "300"))
MAX_POSTS_PER_CYCLE = int(os.getenv("MAX_POSTS_PER_CYCLE", "8"))
MAX_AGE_HOURS = int(os.getenv("MAX_AGE_HOURS", "24"))
DB_PATH = os.getenv("DB_PATH", "sent_ids.txt")
VIDEO_DOWNLOAD = os.getenv("VIDEO_DOWNLOAD", "1") == "1"
YT_COOKIES_FILE = os.getenv("YT_COOKIES_FILE", "")
MAX_VIDEO_MB = 45
CONFIG_PATH = os.getenv("SOURCES_FILE", "sources.yaml")
TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

session = requests.Session()
session.headers.update({"User-Agent": "IRAQ-NEWS-Bot/1.0 (+RSS reader)"})


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_sent():
    try:
        with open(DB_PATH, "r", encoding="utf-8") as f:
            return set(x.strip() for x in f if x.strip())
    except FileNotFoundError:
        return set()


def save_sent(sent):
    # Keep a bounded history so the file does not grow forever.
    with open(DB_PATH, "w", encoding="utf-8") as f:
        for item in list(sent)[-10000:]:
            f.write(item + "\n")


def clean_text(value):
    value = BeautifulSoup(value or "", "html.parser").get_text(" ", strip=True)
    return re.sub(r"\s+", " ", html.unescape(value)).strip()


def translate(text, target):
    """Best-effort Google web translation; returns original text if unavailable."""
    text = clean_text(text)
    if not text:
        return ""
    try:
        url = "https://translate.googleapis.com/translate_a/single"
        response = session.get(
            url,
            params={"client": "gtx", "sl": "auto", "tl": target, "dt": "t", "q": text[:4000]},
            timeout=12,
        )
        response.raise_for_status()
        data = response.json()
        return "".join(part[0] for part in data[0] if part and part[0]).strip()
    except Exception as exc:
        log.warning("Translation to %s failed: %s", target, exc)
        return text


def entry_time(entry):
    for key in ("published", "updated", "created"):
        value = entry.get(key)
        if value:
            try:
                dt = parsedate_to_datetime(value)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt
            except Exception:
                pass
    return datetime.now(timezone.utc)


def get_image(entry):
    for media in entry.get("media_content", []) or []:
        url = media.get("url")
        if url and url.startswith("http"):
            return url
    for media in entry.get("media_thumbnail", []) or []:
        url = media.get("url")
        if url and url.startswith("http"):
            return url
    for link in entry.get("links", []) or []:
        if link.get("type", "").startswith("image/") and link.get("href"):
            return link["href"]
    content = entry.get("summary", "") or ""
    match = re.search(r'<img[^>]+src=["\']([^"\']+)', content, re.I)
    return match.group(1) if match else None


def classify(text, config):
    text = text.lower()
    for category, words in config["keywords"].items():
        if any(word.lower() in text for word in words):
            return category
    return None


def telegram_send(text, image_url=None):
    payload = {"chat_id": CHANNEL_ID, "parse_mode": "HTML", "disable_web_page_preview": "true"}
    try:
        if image_url and len(text) <= 1024:
            response = session.post(
                f"{TELEGRAM_API}/sendPhoto",
                data={**payload, "photo": image_url, "caption": text[:1024]},
                timeout=25,
            )
            if response.ok:
                return True
            log.warning("sendPhoto failed (%s); falling back to text", response.status_code)
        response = session.post(
            f"{TELEGRAM_API}/sendMessage",
            data={**payload, "text": text[:4096]},
            timeout=25,
        )
        response.raise_for_status()
        return True
    except Exception as exc:
        log.error("Telegram send failed: %s", exc)
        return False


CATEGORY_NAMES = {
    "football_results": "⚽ نتيجة مباراة",
    "football_transfers": "🔁 انتقالات اللاعبين",
    "football_awards": "🏆 جوائز وألقاب",
    "football": "⚽ كرة القدم",
    "iraq": "🇮🇶 أخبار العراق",
    "conflict": "🚨 الحرب",
    "video": "🎬 فيديو",
}
CATEGORY_TAGS = {
    "football_results": "#نتائج #كرة_القدم",
    "football_transfers": "#انتقالات #كرة_القدم",
    "football_awards": "#جوائز #كرة_القدم",
    "football": "#كرة_القدم",
    "iraq": "#العراق",
    "conflict": "#الحرب",
    "video": "#فيديو",
}


def split_title(title, source_name):
    """Google News titles end with ' - Publisher'; split it off."""
    if " - " in title:
        head, tail = title.rsplit(" - ", 1)
        if len(tail) < 40:
            return head.strip(), tail.strip()
    return title, source_name


def is_arabic(text):
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return True
    arabic = sum(1 for c in letters if "\u0600" <= c <= "\u06ff")
    return arabic / len(letters) > 0.5


def real_url(link):
    """Bing News links redirect through apiclick.aspx?url=<real article>."""
    if "bing.com/news/apiclick" in link:
        target = parse_qs(urlparse(link).query).get("url")
        if target:
            return target[0]
    return link


def fetch_article(url):
    """Return (body_text, og_image) of the article, or ("", None)."""
    try:
        response = session.get(url, timeout=15)
        response.raise_for_status()
        html_text = response.text
    except Exception as exc:
        log.info("Article fetch failed: %s", exc)
        return "", None
    text = trafilatura.extract(html_text, include_comments=False, include_tables=False) or ""
    if text.lower().startswith("access denied") or len(text) < 150:
        text = ""
    match = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', html_text, re.I)
    return text, match.group(1) if match else None


def build_summary(body, title, limit=650):
    """Take the first paragraphs of the article, cut at a sentence end."""
    paragraphs = [clean_text(p) for p in body.split("\n") if len(clean_text(p)) > 40]
    paragraphs = [p for p in paragraphs if p[:40] not in title and title[:40] not in p]
    out = ""
    for p in paragraphs:
        if len(out) + len(p) > limit:
            if not out:
                cut = p[:limit]
                end = max(cut.rfind("."), cut.rfind("؟"), cut.rfind("!"))
                out = cut[: end + 1] if end > limit // 2 else cut.rsplit(" ", 1)[0] + "…"
            break
        out += ("\n\n" if out else "") + p
    return out


def make_post(entry, source_name, category):
    title = clean_text(entry.get("title", "خبر جديد"))
    title, publisher = split_title(title, entry.get("news_source") or source_name)
    if not is_arabic(title):
        title = translate(title, "ar")
    link = real_url(entry.get("link", ""))
    snippet = clean_text(entry.get("summary", "") or entry.get("description", ""))
    snippet, _ = split_title(snippet, "")
    body, og_image = fetch_article(link) if category != "video" else ("", None)
    summary = build_summary(body, title) if body else ""
    if not summary and snippet and not (snippet[:40] in title or title[:40] in snippet):
        summary = snippet[:650]
    if summary and not is_arabic(summary):
        summary = translate(summary, "ar")
    lines = [f"<b>{CATEGORY_NAMES.get(category, '📰 أخبار')}</b>", "", f"<b>{html.escape(title)}</b>"]
    if summary:
        lines += ["", html.escape(summary)]
    lines += ["", f"📰 {html.escape(publisher)}"]
    if link:
        lines.append(f'🔗 <a href="{html.escape(link, quote=True)}">التفاصيل</a>')
    lines += ["", CATEGORY_TAGS.get(category, "#أخبار")]
    return "\n".join(lines), get_image(entry) or og_image


def download_video(url, workdir):
    """Download a video (<= MAX_VIDEO_MB) with yt-dlp. Returns a file path or None."""
    cmd = [
        "yt-dlp", "--no-playlist", "--quiet", "--no-warnings",
        "--max-filesize", f"{MAX_VIDEO_MB}M",
        "-f", f"best[filesize<{MAX_VIDEO_MB}M][ext=mp4]/best[height<=480][ext=mp4]/best[filesize<{MAX_VIDEO_MB}M]",
        "-o", os.path.join(workdir, "video.%(ext)s"),
    ]
    if YT_COOKIES_FILE:
        cmd += ["--cookies", YT_COOKIES_FILE]
    try:
        subprocess.run(cmd + [url], check=True, capture_output=True, timeout=180)
    except Exception as exc:
        log.warning("Video download failed: %s", getattr(exc, "stderr", exc))
        return None
    files = [os.path.join(workdir, f) for f in os.listdir(workdir)]
    if files and os.path.getsize(files[0]) <= MAX_VIDEO_MB * 1024 * 1024:
        return files[0]
    return None


def telegram_send_video(caption, url):
    """Upload the video file; if that is impossible, send the link so Telegram
    shows its own video preview."""
    if VIDEO_DOWNLOAD and shutil.which("yt-dlp"):
        workdir = tempfile.mkdtemp(prefix="vid")
        try:
            path = download_video(url, workdir)
            if path:
                with open(path, "rb") as f:
                    response = session.post(
                        f"{TELEGRAM_API}/sendVideo",
                        data={"chat_id": CHANNEL_ID, "parse_mode": "HTML",
                              "caption": caption[:1024], "supports_streaming": "true"},
                        files={"video": f},
                        timeout=300,
                    )
                if response.ok:
                    return True
                log.warning("sendVideo failed (%s); sending link", response.status_code)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
    try:
        response = session.post(
            f"{TELEGRAM_API}/sendMessage",
            data={"chat_id": CHANNEL_ID, "parse_mode": "HTML", "text": caption[:4096]},
            timeout=25,
        )
        response.raise_for_status()
        return True
    except Exception as exc:
        log.error("Telegram send failed: %s", exc)
        return False


def item_id(entry):
    raw = entry.get("id") or entry.get("guid") or entry.get("link") or entry.get("title", "")
    return hashlib.sha256(str(raw).encode("utf-8")).hexdigest()


def fetch_feed(source):
    try:
        response = session.get(source["url"], timeout=20)
        response.raise_for_status()
        return feedparser.parse(response.content).entries
    except Exception as exc:
        log.warning("Feed %s failed: %s", source.get("name"), exc)
        return []


def run_cycle(config, sent):
    candidates = []
    now = datetime.now(timezone.utc)
    for source in config["feeds"]:
        for entry in fetch_feed(source):
            uid = item_id(entry)
            if uid in sent:
                continue
            published = entry_time(entry)
            if (now - published).total_seconds() > MAX_AGE_HOURS * 3600:
                continue
            text = clean_text(entry.get("title", "") + " " + entry.get("summary", ""))
            if source.get("type") == "video":
                candidates.append((published, uid, entry, source, "video"))
                continue
            if any(w in text for w in config.get("exclude", [])):
                continue
            category = classify(text, config)
            if not category:
                continue
            if category.startswith("football") and not any(
                w in text for w in config.get("football_scope", [])
            ):
                continue
            candidates.append((published, uid, entry, source, category))

    candidates.sort(key=lambda item: item[0], reverse=True)
    posted = 0
    seen_titles = set()
    limits = config.get("limits", {})
    per_cat = {}
    for _, uid, entry, source, category in candidates:
        if posted >= MAX_POSTS_PER_CYCLE:
            break
        title_key = clean_text(entry.get("title", ""))[:50]
        if title_key in seen_titles:
            continue
        if per_cat.get(category, 0) >= limits.get(category, MAX_POSTS_PER_CYCLE):
            continue
        message, image_url = make_post(entry, source["name"], category)
        if category == "video":
            ok = telegram_send_video(message, entry.get("link", ""))
        else:
            ok = telegram_send(message, image_url)
        if ok:
            sent.add(uid)
            posted += 1
            per_cat[category] = per_cat.get(category, 0) + 1
            seen_titles.add(title_key)
            save_sent(sent)
            time.sleep(1.2)
    log.info("Cycle complete: %s new posts; %s candidates", posted, len(candidates))


def main():
    config = load_config()
    sent = load_sent()
    log.info("IRAQ-NEWS started. Poll interval: %ss", POLL_SECONDS)
    while True:
        try:
            run_cycle(config, sent)
        except Exception:
            log.exception("Unexpected cycle error")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
