import os
import re
import time
import html
import logging
import hashlib
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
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
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "240"))
MAX_POSTS_PER_CYCLE = int(os.getenv("MAX_POSTS_PER_CYCLE", "8"))
MAX_AGE_HOURS = int(os.getenv("MAX_AGE_HOURS", "24"))
DB_PATH = os.getenv("DB_PATH", "sent_ids.txt")
VIDEO_DOWNLOAD = os.getenv("VIDEO_DOWNLOAD", "1") == "1"
YT_COOKIES_FILE = os.getenv("YT_COOKIES_FILE", "")
MAX_VIDEO_MB = 45
TITLES_PATH = os.getenv("TITLES_PATH", "sent_titles.txt")
SIMILARITY = 0.4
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
    "iraq_incident": "🚨 حدث عاجل في العراق",
    "football_results": "⚽ نتيجة مباراة",
    "football_transfers": "🔁 انتقالات اللاعبين",
    "football_awards": "🏆 جوائز وألقاب",
    "football": "⚽ كرة القدم",
    "iraq": "🇮🇶 أخبار العراق",
    "conflict": "🚨 الحرب",
    "video": "🎬 فيديو",
}
CATEGORY_TAGS = {
    "iraq_incident": "#العراق #عاجل",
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
    # The same article reached through different Bing queries has different
    # click ids but the same real URL, so identify items by the real URL.
    link = real_url(entry.get("link", "")) if entry.get("link") else ""
    raw = link or entry.get("id") or entry.get("guid") or entry.get("title", "")
    return hashlib.sha256(str(raw).encode("utf-8")).hexdigest()


def fetch_feed(source):
    try:
        response = session.get(source["url"], timeout=20)
        response.raise_for_status()
        return feedparser.parse(response.content).entries
    except Exception as exc:
        log.warning("Feed %s failed: %s", source.get("name"), exc)
        return []


ARABIC_NORMALIZE = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي"})
STOPWORDS = {"في", "من", "على", "الى", "عن", "مع", "بعد", "قبل", "هذا", "هذه", "ان", "كما", "بين", "الذي", "التي",
             "ذلك", "حول", "خلال", "ضد", "الي", "يوم", "اليوم", "امس", "عاجل", "فيديو", "صور"}
# Words that appear in many unrelated headlines: they do not prove two items are the same story.
GENERIC = {"عراق", "عراقي", "عراقيه", "بغداد", "رئيس", "وزير", "وزاره", "مجلس", "حكومه", "قبض", "متهم",
           "اعلن", "يعلن", "يبحث", "يؤكد", "تفاصيل", "خبر", "اخبار", "قرار", "لقاء", "يلتقي", "بحث"}


def stem(word):
    for prefix in ("وال", "بال", "لل", "ال", "و"):
        if word.startswith(prefix) and len(word) - len(prefix) >= 3:
            word = word[len(prefix):]
            break
    if len(word) >= 5 and word[0] in "يتنا":
        word = word[1:]
    if len(word) >= 5 and word[-1] in "هنيا":
        word = word[:-1]
    return word


def title_tokens(title):
    title = re.sub(r"[\u064b-\u0652\u0640]", "", title).lower().translate(ARABIC_NORMALIZE)
    out = set()
    for w in re.findall(r"[\w]+", title):
        if w in STOPWORDS or (len(w) <= 2 and not w.isdigit()):
            continue
        w = stem(w)
        if w not in GENERIC and len(w) > 1:
            out.add(w)
    return frozenset(out)


def is_duplicate(tokens, known, strict=False):
    """Same story reported by another outlet: enough distinctive words overlap.
    strict (football): the same club can have many different stories, so ask for more."""
    if len(tokens) < 2:
        return False
    for other in known:
        common = tokens & other
        n = len(common)
        if not n:
            continue
        ratio = n / min(len(tokens), len(other))
        latin = any(re.match(r"[a-z0-9]", w) and len(w) >= 2 for w in common)
        if strict:
            if n >= 4 and ratio >= 0.5:
                return True
        elif (n >= 3 and ratio >= 0.3) or (n >= 2 and ratio >= 0.25) or (latin and n >= 2):
            return True
    return False


def load_titles():
    try:
        with open(TITLES_PATH, "r", encoding="utf-8") as f:
            return [frozenset(line.split()) for line in f if line.strip()][-600:]
    except FileNotFoundError:
        return []


def save_titles(titles):
    with open(TITLES_PATH, "w", encoding="utf-8") as f:
        for tokens in titles[-600:]:
            f.write(" ".join(sorted(tokens)) + "\n")


def categorize(text, source, config, iraq_words, allow_source_category=True):
    """Return the category of an item, or None if it is not wanted."""
    if any(w in text for w in config.get("exclude", [])):
        return None
    category = classify(text, config)
    if not category and allow_source_category and source.get("category") and any(
        w in text for w in iraq_words + config.get("iraq_extra", [])
    ):
        category = source["category"]
    if not category:
        return None
    if category == "iraq_incident" and not any(w in text for w in iraq_words):
        return None
    if category.startswith("football") and not (
        any(w in text for w in config.get("football_scope", []))
        and any(w in text for w in config.get("football_context", []))
    ):
        return None
    return category


def is_saturated(tokens, known, cap):
    """Many outlets cover one event. After `cap` posts that share two or more
    distinctive words with this headline, stop posting more about it."""
    if len(tokens) < 2:
        return False
    count = sum(1 for other in known if len(tokens & other) >= 2)
    return count >= cap


PRIORITY = {"iraq_incident": 0, "iraq": 1, "football_results": 2, "football_transfers": 3,
            "football_awards": 4, "football": 5, "conflict": 6, "video": 7}


def run_cycle(config, sent, titles, seed=False):
    candidates = []
    now = datetime.now(timezone.utc)
    iraq_words = config["keywords"].get("iraq", [])
    with ThreadPoolExecutor(max_workers=8) as pool:
        fetched = list(pool.map(fetch_feed, config["feeds"]))
    for source, entries in zip(config["feeds"], fetched):
        for entry in entries:
            uid = item_id(entry)
            if uid in sent:
                continue
            published = entry_time(entry)
            if (now - published).total_seconds() > MAX_AGE_HOURS * 3600:
                continue
            text = clean_text(entry.get("title", "") + " " + entry.get("summary", ""))
            if source.get("type") == "video":
                # Only videos that are about our topics, not every upload of a channel.
                if categorize(text, source, config, iraq_words, allow_source_category=False) not in (None, "conflict"):
                    candidates.append((published, uid, entry, source, "video"))
                continue
            category = categorize(text, source, config, iraq_words)
            if not category:
                continue
            candidates.append((published, uid, entry, source, category))

    # Most important category first, newest first inside it.
    candidates.sort(key=lambda c: c[0], reverse=True)
    candidates.sort(key=lambda c: PRIORITY.get(c[4], 9))
    posted = 0
    limits = config.get("limits", {})
    per_cat = {}
    for _, uid, entry, source, category in candidates:
        if posted >= MAX_POSTS_PER_CYCLE and not seed:
            break
        tokens = title_tokens(split_title(clean_text(entry.get("title", "")), "")[0])
        if is_duplicate(tokens, titles, strict=category.startswith("football") or category == "video"):
            sent.add(uid)
            continue
        cap = 3 if category.startswith("football") else 2
        if is_saturated(tokens, titles, cap):
            sent.add(uid)
            continue
        if seed:
            # First start on an empty disk: remember what is already out there
            # instead of re-posting it.
            sent.add(uid)
            titles.append(tokens)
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
            titles.append(tokens)
            log.info("Posted [%s] %s", category, clean_text(entry.get("title", ""))[:90])
            posted += 1
            per_cat[category] = per_cat.get(category, 0) + 1
            time.sleep(1.2)
    save_sent(sent)
    save_titles(titles)
    if seed:
        log.info("First start: marked %s current items as already seen, nothing posted", len(sent))
    else:
        log.info("Cycle complete: %s new posts; %s candidates", posted, len(candidates))


def main():
    config = load_config()
    seed = not os.path.exists(DB_PATH)
    sent = load_sent()
    titles = load_titles()
    log.info("IRAQ-NEWS started. Poll interval: %ss", POLL_SECONDS)
    while True:
        try:
            run_cycle(config, sent, titles, seed)
            seed = False
        except Exception:
            log.exception("Unexpected cycle error")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
