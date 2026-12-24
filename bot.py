"""Post recent global headlines to Discord using free Google News RSS feeds."""

from __future__ import annotations

import json
import os
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class Topic:
    name: str
    emoji: str
    query: str


TOPICS = (
    Topic(
        "Войны и конфликты",
        "⚔️",
        'war OR conflict OR invasion OR война OR конфликт OR вторжение OR Украина OR Gaza OR Israel OR Sudan OR Iran',
    ),
    Topic(
        "Искусственный интеллект",
        "🤖",
        '"artificial intelligence" OR AI OR ИИ OR нейросеть OR ChatGPT OR OpenAI OR Anthropic',
    ),
    Topic(
        "Санкции",
        "🧾",
        'sanctions OR санкции OR embargo OR "trade restrictions" OR ограничения',
    ),
    Topic(
        "Забавное и необычное",
        "😄",
        '"weird news" OR "odd news" OR "funny news" OR "забавные новости" OR "необычные новости" OR курьез OR курьёз',
    ),
)

FEED_URL = "https://news.google.com/rss/search?"
MAX_AGE = timedelta(hours=8)
STATE_RETENTION = timedelta(days=30)
MAX_PER_TOPIC = 3
MAX_PER_RUN = 4
MAX_TITLE_LENGTH = 140
MAX_SOURCE_LENGTH = 60
MAX_MESSAGE_LENGTH = 1800


def log(message: str) -> None:
    print(message, flush=True)


def load_state(path: Path) -> dict[str, float]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        posted = raw.get("posted", {})
        return {
            str(url): float(timestamp)
            for url, timestamp in posted.items()
            if isinstance(url, str) and isinstance(timestamp, (int, float))
        }
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        log(f"::warning::Не удалось прочитать историю отправок: {exc}")
        return {}


def save_state(path: Path, posted: dict[str, float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".tmp")
    temporary_path.write_text(
        json.dumps({"posted": posted}, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    temporary_path.replace(path)


def parse_date(value: str | None, now: datetime) -> datetime:
    if not value:
        return now
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return now


def fetch_topic(topic: Topic, now: datetime) -> list[dict[str, str | float]]:
    query = f"({topic.query}) when:6h"
    params = urlencode({"q": query, "hl": "ru", "gl": "US", "ceid": "US:ru"})
    request = Request(
        FEED_URL + params,
        headers={"User-Agent": "Mozilla/5.0 (compatible; FreeDiscordNewsBot/1.0)"},
    )
    with urlopen(request, timeout=20) as response:
        root = ET.fromstring(response.read())

    channel = root.find("channel")
    if channel is None:
        return []

    stories: list[dict[str, str | float]] = []
    cutoff = now - MAX_AGE
    for item in channel.findall("item"):
        title = (item.findtext("title") or "").strip()
        url = (item.findtext("link") or "").strip()
        published = parse_date(item.findtext("pubDate"), now)
        source = (item.findtext("source") or "Источник").strip()

        if not title or not url or urlparse(url).scheme not in {"http", "https"}:
            continue
        if published < cutoff or published > now + timedelta(hours=1):
            continue

        stories.append(
            {
                "title": title,
                "url": url,
                "source": source,
                "published": published.timestamp(),
                "topic": topic.name,
                "emoji": topic.emoji,
            }
        )

    stories.sort(key=lambda story: float(story["published"]), reverse=True)
    return stories


def safe_markdown(value: str) -> str:
    for character in ("\\", "*", "_", "~", "`", "|", "[", "]"):
        value = value.replace(character, "\\" + character)
    return value


def choose_stories(
    by_topic: dict[str, list[dict[str, str | float]]], posted: dict[str, float]
) -> list[dict[str, str | float]]:
    chosen: list[dict[str, str | float]] = []
    chosen_urls: set[str] = set()
    cursors = {topic.name: 0 for topic in TOPICS}
    for _ in range(MAX_PER_TOPIC):
        added_story = False
        for topic in TOPICS:
            candidates = by_topic.get(topic.name, [])
            index = cursors[topic.name]
            while index < len(candidates) and (
                str(candidates[index]["url"]) in posted
                or str(candidates[index]["url"]) in chosen_urls
            ):
                index += 1
            cursors[topic.name] = index + 1
            if index < len(candidates):
                story = candidates[index]
                chosen.append(story)
                chosen_urls.add(str(story["url"]))
                added_story = True
                if len(chosen) >= MAX_PER_RUN:
                    return chosen
        if not added_story:
            break
    return chosen


def format_story(story: dict[str, str | float]) -> str:
    title = str(story["title"])[:MAX_TITLE_LENGTH]
    if len(str(story["title"])) > MAX_TITLE_LENGTH:
        title = title.rstrip() + "…"
    source = str(story["source"])[:MAX_SOURCE_LENGTH]
    if len(str(story["source"])) > MAX_SOURCE_LENGTH:
        source = source.rstrip() + "…"
    published = datetime.fromtimestamp(float(story["published"]), timezone.utc)
    url = str(story["url"]).replace(")", "%29").replace(" ", "%20")
    return (
        f"{story['emoji']} **{safe_markdown(str(story['topic']))}**\n"
        f"[{safe_markdown(title)}]({url})\n"
        f"{safe_markdown(source)} · {published:%d.%m %H:%M UTC}"
    )


def make_batches(stories: list[dict[str, str | float]]) -> list[list[dict[str, str | float]]]:
    batches: list[list[dict[str, str | float]]] = []
    current: list[dict[str, str | float]] = []
    current_length = 0
    for story in stories:
        rendered_length = len(format_story(story))
        extra_length = rendered_length + (2 if current else 0)
        if current and current_length + extra_length > MAX_MESSAGE_LENGTH:
            batches.append(current)
            current = []
            current_length = 0
            extra_length = rendered_length
        current.append(story)
        current_length += extra_length
    if current:
        batches.append(current)
    return batches


def validate_webhook_url(webhook_url: str) -> None:
    parsed = urlparse(webhook_url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in {"discord.com", "discordapp.com"}
        or not parsed.path.startswith("/api/webhooks/")
    ):
        raise ValueError("DISCORD_WEBHOOK_URL должен быть URL вебхука Discord.")


def send_batch(webhook_url: str, stories: list[dict[str, str | float]]) -> None:
    content = "\n\n".join(format_story(story) for story in stories)
    payload = json.dumps(
        {"content": content, "allowed_mentions": {"parse": []}},
        ensure_ascii=False,
    ).encode("utf-8")
    request = Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "FreeDiscordNewsBot/1.0"},
        method="POST",
    )
    with urlopen(request, timeout=20) as response:
        if response.status < 200 or response.status >= 300:
            raise RuntimeError(f"Discord ответил HTTP {response.status}.")


def main() -> int:
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook_url:
        log("::error::Не задан секрет DISCORD_WEBHOOK_URL.")
        return 1
    try:
        validate_webhook_url(webhook_url)
    except ValueError as exc:
        log(f"::error::{exc}")
        return 1

    state_path = Path(os.environ.get("STATE_PATH", "state/state.json"))
    now = datetime.now(timezone.utc)
    posted = load_state(state_path)
    cutoff_timestamp = (now - STATE_RETENTION).timestamp()
    posted = {url: timestamp for url, timestamp in posted.items() if timestamp >= cutoff_timestamp}

    by_topic: dict[str, list[dict[str, str | float]]] = {}
    successful_feeds = 0
    for topic in TOPICS:
        try:
            by_topic[topic.name] = fetch_topic(topic, now)
            successful_feeds += 1
            log(f"{topic.name}: найдено {len(by_topic[topic.name])} свежих заголовков")
        except (HTTPError, URLError, TimeoutError, ET.ParseError, OSError) as exc:
            by_topic[topic.name] = []
            log(f"::warning::{topic.name}: не удалось получить ленту: {exc}")

    if successful_feeds == 0:
        log("::error::Не удалось загрузить ни одну новостную ленту.")
        return 1

    stories = choose_stories(by_topic, posted)
    if not stories:
        log("Новых заголовков нет.")
        save_state(state_path, posted)
        return 0

    sent_count = 0
    for batch in make_batches(stories):
        try:
            send_batch(webhook_url, batch)
        except (HTTPError, URLError, TimeoutError, OSError, RuntimeError) as exc:
            log(f"::warning::Не получилось отправить часть новостей в Discord: {exc}")
            break
        sent_count += len(batch)
        sent_at = time.time()
        for story in batch:
            posted[str(story["url"])] = sent_at
        save_state(state_path, posted)

    log(f"Отправлено заголовков: {sent_count}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
