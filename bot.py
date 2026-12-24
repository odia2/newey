"""Publish concise, source-linked news cards to a Discord webhook."""

from __future__ import annotations

import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class Source:
    name: str
    feed: str
    hosts: tuple[str, ...]
    paths: tuple[str, ...]


@dataclass(frozen=True)
class Topic:
    key: str
    name: str
    pattern: re.Pattern[str]
    color: int


SOURCES = (
    Source(
        "BBC News Русская служба",
        "https://feeds.bbci.co.uk/russian/rss.xml",
        ("bbc.com", "www.bbc.com", "bbc.co.uk", "www.bbc.co.uk"),
        ("/russian/",),
    ),
    Source(
        "Deutsche Welle",
        "https://rss.dw.com/xml/rss-ru-all",
        ("dw.com", "www.dw.com"),
        ("/ru/",),
    ),
    Source(
        "Новости ООН",
        "https://news.un.org/feed/subscribe/ru/news/all/rss.xml",
        ("news.un.org",),
        ("/ru/", "/feed/view/ru/"),
    ),
)

TOPICS = (
    Topic("war", "Войны и конфликты", re.compile(
        r"войн|военн|конфликт|вторжен|обстрел|боев(?:ые|ых|ые)|"
        r"прекращени[ея] огня|перемири|мирн\w* переговора", re.I
    ), 0x9B4545),
    Topic("ai", "Искусственный интеллект", re.compile(
        r"искусственн\w* интеллект|нейросет|генеративн\w* ИИ|\bИИ\b|"
        r"\bAI\b|ChatGPT|OpenAI|Anthropic|нейронн\w* сет", re.I
    ), 0x476C9B),
    Topic("sanctions", "Санкции", re.compile(
        r"санкци|эмбарго|экспортн\w* контрол|ограничени\w* экспорт", re.I
    ), 0x8A7048),
    Topic("unusual", "Необычные новости", re.compile(
        r"курь[её]з|забавн|смешн|необычн\w* (?:случа|истори|находк)|"
        r"побил\w* рекорд|установил\w* рекорд", re.I
    ), 0x587A62),
)

MAX_AGE = timedelta(hours=24)
HISTORY_AGE = timedelta(days=30)
TITLE_HISTORY_AGE = timedelta(hours=48)
MAX_PER_RUN = 4
MAX_SUMMARY_LENGTH = 360
USER_AGENT = "GlobalNewsCards/2.0"
MEDIA = "{http://search.yahoo.com/mrss/}"
IMAGE_HOSTS = (
    "bbci.co.uk", "bbc.com", "bbc.co.uk", "dw.com", "dw.de",
    "un.org", "unitednations.entermediadb.net",
)


def log(message: str) -> None:
    print(message, flush=True)


class TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def plain_text(value: str) -> str:
    parser = TextParser()
    parser.feed(unescape(value))
    return " ".join(" ".join(parser.parts).split())


def summarize(description: str) -> str:
    text = plain_text(description)
    sentences = re.split(r"(?<=[.!?])\s+", text)
    result = " ".join(sentences[:2]).strip()
    if len(result) > MAX_SUMMARY_LENGTH:
        result = result[:MAX_SUMMARY_LENGTH].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    return result


def article_url(raw: str, source: Source) -> str | None:
    try:
        parts = urlsplit(raw.strip())
        if parts.scheme not in ("http", "https") or parts.hostname not in source.hosts:
            return None
        if not any(parts.path.startswith(prefix) for prefix in source.paths):
            return None
        path = parts.path.replace("/feed/view/ru/", "/ru/", 1)
        path = quote(path, safe="/%:@!$&'()*+,;=-._~")
        return urlunsplit(("https", parts.hostname, path, "", ""))
    except ValueError:
        return None


def image_url(raw: str | None, base: str = "") -> str | None:
    if not raw:
        return None
    try:
        parts = urlsplit(urljoin(base, raw.strip()))
        host = parts.hostname or ""
        if parts.scheme != "https" or not any(
            host == allowed or host.endswith("." + allowed) for allowed in IMAGE_HOSTS
        ):
            return None
        return quote(urlunsplit(parts), safe=":/?&=%#@+;,~!$'()*[]")
    except ValueError:
        return None


def classify(title: str, description: str) -> Topic | None:
    if re.search(r"главные (?:новости|события) дня|в прямом эфире|онлайн-трансляц", title, re.I):
        return None
    for text in (title, description):
        for topic in TOPICS:
            if topic.pattern.search(text):
                if topic.key == "unusual" and re.search(
                    r"погиб|смерт|жертв|убит|войн|катастроф", title, re.I
                ):
                    return None
                return topic
    return None


def published_date(value: str) -> datetime | None:
    try:
        result = parsedate_to_datetime(value)
        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)
        return result.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def fetch_feed(source: Source, now: datetime) -> list[dict]:
    request = Request(source.feed, headers={"User-Agent": USER_AGENT})
    with urlopen(request, timeout=20) as response:
        root = ET.fromstring(response.read(4_000_000))
    stories = []
    for item in root.findall("./channel/item"):
        url = article_url(item.findtext("link") or "", source)
        title = plain_text(item.findtext("title") or "")
        description = plain_text(item.findtext("description") or "")
        published = published_date(item.findtext("pubDate") or "")
        if not url or not title or len(description) < 45 or not published:
            continue
        if not now - MAX_AGE <= published <= now + timedelta(hours=1):
            continue
        topic = classify(title, description)
        if not topic:
            continue
        picture = None
        for tag in (MEDIA + "thumbnail", MEDIA + "content", "enclosure"):
            for element in item.findall(tag):
                if tag == "enclosure" and not element.get("type", "").startswith("image/"):
                    continue
                picture = image_url(element.get("url"), url)
                if picture:
                    break
            if picture:
                break
        stories.append({
            "url": url,
            "title": title[:256],
            "summary": summarize(description),
            "source": source.name,
            "published": published,
            "topic": topic,
            "picture": picture,
            "source_config": source,
        })
    return stories


class ImageMetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.images: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "meta":
            return
        values = {key.lower(): value or "" for key, value in attrs}
        kind = (values.get("property") or values.get("name") or "").lower()
        if kind in ("og:image", "twitter:image", "twitter:image:src") and values.get("content"):
            self.images.append(values["content"])


def find_picture(story: dict) -> str | None:
    if story["picture"]:
        return story["picture"]
    try:
        request = Request(story["url"], headers={"User-Agent": USER_AGENT})
        with urlopen(request, timeout=12) as response:
            final_url = article_url(response.geturl(), story["source_config"])
            if not final_url:
                return None
            page = response.read(1_500_000).decode("utf-8", errors="replace")
        parser = ImageMetaParser()
        parser.feed(page)
        return next(
            (url for raw in parser.images if (url := image_url(raw, final_url))), None
        )
    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        return None


def load_history(path: Path) -> tuple[dict[str, float], dict[str, str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        posted = {
            key: float(value) for key, value in data.get("posted", {}).items()
            if isinstance(key, str) and isinstance(value, (int, float))
        }
        titles = {
            key: value for key, value in data.get("titles", {}).items()
            if key in posted and isinstance(value, str)
        }
        return posted, titles
    except FileNotFoundError:
        return {}, {}
    except (OSError, ValueError, TypeError, AttributeError):
        log("::warning::История публикаций не прочитана.")
        return {}, {}


def save_history(path: Path, posted: dict[str, float], titles: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps({"posted": posted, "titles": titles}, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    temporary.replace(path)


def title_tokens(title: str) -> set[str]:
    return set(re.findall(r"[а-яёa-z0-9]{4,}", title.lower()))


def similar_title(title: str, previous: list[str]) -> bool:
    words = title_tokens(title)
    if len(words) < 4:
        return False
    for other in previous:
        other_words = title_tokens(other)
        common = len(words & other_words)
        union = len(words | other_words)
        if common >= 4 and union and common / union >= 0.65:
            return True
    return False


def select_stories(
    stories: list[dict], posted: dict[str, float], titles: dict[str, str], now: datetime
) -> list[dict]:
    recent_cutoff = (now - TITLE_HISTORY_AGE).timestamp()
    previous = [title for url, title in titles.items() if posted.get(url, 0) >= recent_cutoff]
    chosen = []
    used_urls = set(posted)
    stories.sort(key=lambda story: story["published"], reverse=True)
    for topic in TOPICS:
        for story in stories:
            if story["topic"].key != topic.key or story["url"] in used_urls:
                continue
            if similar_title(story["title"], previous):
                continue
            chosen.append(story)
            used_urls.add(story["url"])
            previous.append(story["title"])
            break
        if len(chosen) >= MAX_PER_RUN:
            break
    return chosen


def custom_illustration(topic: Topic) -> str | None:
    # Optional images supplied in the repository take precedence over source photos.
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    commit = os.environ.get("GITHUB_SHA", "")
    asset = Path("assets") / (topic.key + ".png")
    if repository and commit and asset.is_file():
        return f"https://raw.githubusercontent.com/{repository}/{commit}/{asset.as_posix()}"
    return None


def make_embed(story: dict) -> dict:
    topic = story["topic"]
    illustration = custom_illustration(topic)
    picture = illustration or find_picture(story)
    source_label = story["source"]
    if illustration:
        source_label += " · Иллюстрация"
    embed = {
        "author": {"name": topic.name},
        "title": story["title"],
        "url": story["url"],
        "description": story["summary"],
        "color": topic.color,
        "footer": {"text": source_label},
        "timestamp": story["published"].isoformat(),
    }
    if picture:
        embed["thumbnail"] = {"url": picture}
    return embed


def send_card(webhook: str, story: dict) -> None:
    payload = json.dumps(
        {"embeds": [make_embed(story)], "allowed_mentions": {"parse": []}},
        ensure_ascii=False,
    ).encode("utf-8")
    for attempt in range(3):
        request = Request(
            webhook, data=payload, method="POST",
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        )
        try:
            with urlopen(request, timeout=20) as response:
                if not 200 <= response.status < 300:
                    raise RuntimeError("Discord не принял сообщение.")
            return
        except HTTPError as exc:
            if exc.code != 429 or attempt == 2:
                raise
            try:
                delay = float(exc.headers.get("Retry-After", "2"))
            except (TypeError, ValueError):
                delay = 2
            time.sleep(min(max(delay, 1), 30))


def main() -> int:
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    try:
        parts = urlsplit(webhook)
        valid = (
            parts.scheme == "https" and parts.hostname in ("discord.com", "discordapp.com")
            and parts.path.startswith("/api/webhooks/")
        )
    except ValueError:
        valid = False
    if not valid:
        log("::error::Проверь секрет DISCORD_WEBHOOK_URL.")
        return 1

    path = Path(os.environ.get("STATE_PATH", "state/state.json"))
    now = datetime.now(timezone.utc)
    posted, titles = load_history(path)
    cutoff = (now - HISTORY_AGE).timestamp()
    posted = {url: stamp for url, stamp in posted.items() if stamp >= cutoff}
    titles = {url: title for url, title in titles.items() if url in posted}
    save_history(path, posted, titles)

    stories = []
    available = 0
    for source in SOURCES:
        try:
            items = fetch_feed(source, now)
            stories.extend(items)
            available += 1
            log(f"{source.name}: подходящих новостей {len(items)}")
        except (HTTPError, URLError, TimeoutError, OSError, ET.ParseError) as exc:
            log(f"::warning::{source.name}: лента недоступна ({type(exc).__name__}).")
    if not available:
        log("::error::Все новостные ленты недоступны.")
        return 1

    selected = select_stories(stories, posted, titles, now)
    sent = 0
    for story in selected:
        try:
            send_card(webhook, story)
        except (HTTPError, URLError, TimeoutError, OSError, RuntimeError) as exc:
            status = f"HTTP {exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__
            log(f"::error::Не удалось отправить карточку в Discord ({status}).")
            return 1
        posted[story["url"]] = time.time()
        titles[story["url"]] = story["title"]
        save_history(path, posted, titles)
        sent += 1
        time.sleep(0.7)
    log(f"Отправлено карточек: {sent}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
