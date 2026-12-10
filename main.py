import os
import re
import time
import html
import logging
import hashlib
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import feedparser
import requests
import yaml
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
        if image_url:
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


def make_post(entry, source_name, category):
    title = clean_text(entry.get("title", "خبر جديد"))
    summary = clean_text(entry.get("summary", "") or entry.get("description", ""))
    summary = summary[:900]
    link = entry.get("link", "")
    arabic_title = translate(title, "ar")
    arabic_summary = translate(summary, "ar") if summary else ""
    english_title = translate(title, "en")
    english_summary = translate(summary, "en") if summary else ""
    category_names = {
        "iraq": "🇮🇶 أخبار العراق",
        "conflict": "🌍 الحروب والنزاعات",
        "football": "⚽ كرة القدم",
    }
    date_text = entry_time(entry).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"<b>{category_names.get(category, '📰 أخبار')}</b>",
        "",
        f"<b>🇮🇶 العربية</b>",
        f"<b>{html.escape(arabic_title)}</b>",
    ]
    if arabic_summary:
        lines.append(html.escape(arabic_summary))
    lines += ["", "<b>🇬🇧 English</b>", f"<b>{html.escape(english_title)}</b>"]
    if english_summary:
        lines.append(html.escape(english_summary))
    lines += ["", f"🕒 {date_text}", f"📰 المصدر: {html.escape(source_name)}"]
    if link:
        lines.append(f'🔗 <a href="{html.escape(link, quote=True)}">اقرأ التفاصيل | Read more</a>')
    lines += ["", "#IRAQ_NEWS"]
    return "\n".join(lines), get_image(entry)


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
            category = classify(text, config)
            if not category:
                continue
            candidates.append((published, uid, entry, source, category))

    candidates.sort(key=lambda item: item[0], reverse=True)
    posted = 0
    for _, uid, entry, source, category in candidates:
        if posted >= MAX_POSTS_PER_CYCLE:
            break
        message, image_url = make_post(entry, source["name"], category)
        if telegram_send(message, image_url):
            sent.add(uid)
            posted += 1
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
