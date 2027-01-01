"""ai_tool_hub の書き出しと ai-radar の RSS から承認待ちの下書きを作る。"""

from __future__ import annotations

import json
import re
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .config import Config
from .qa import Article, article_post, read_rss, select_weekly
from .queue import JST, Draft, create_draft, list_drafts, posts_of, save_new
from .xtext import LIMIT, URL_RE, pack_blocks, weighted_length

HUB_KIND = "ai-hub"
RADAR_KIND = "ai-radar"
# 体験の捏造と誇大表現。部分一致なので「使ってみたい」なども安全側で却下する。
PROHIBITED_PHRASES = (
    "使ってみた",
    "買ってよかった",
    "実際に毎日使っています",
    "絶対稼げる",
    "完全放置で",
)
DISCLOSURE_RE = re.compile(
    r"(?<!\w)#(?:PR|広告|プロモーション)(?!\w)"
    r"|[【\[](?:PR|広告|プロモーション)[】\]]"
    r"|^[ \t]*PR[ \t]*(?::|$)",
    re.IGNORECASE | re.MULTILINE,
)
DISCLOSURE_PREFIX = "#PR\n"
X_CHANNELS = {"x", "twitter"}


@dataclass
class ImportResult:
    imported: list[str] = field(default_factory=list)
    duplicates: int = 0
    other_channels: int = 0
    rejected: list[tuple[str, str]] = field(default_factory=list)


def load_items(path: Path) -> list[object]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise ValueError(f"JSON として読み取れません: {path}") from error
    items = raw.get("items") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError('入力は JSON 配列または {"items": [...]} にしてください')
    return items


def find_prohibited(text: str) -> list[str]:
    """空白・全半角・ゼロ幅文字の違いを無視して禁止表現を探す。"""
    compact = "".join(
        char
        for char in unicodedata.normalize("NFKC", text)
        if not char.isspace() and unicodedata.category(char) != "Cf"
    )
    return [phrase for phrase in PROHIBITED_PHRASES if phrase in compact]


def has_disclosure(text: str) -> bool:
    """URL のフラグメントを除いた本文に広告表記があるか調べる。"""
    return bool(DISCLOSURE_RE.search(unicodedata.normalize("NFKC", URL_RE.sub(" ", text))))


def item_key(item: Draft) -> str:
    for name in ("id", "slug"):
        value = item.get(name)
        if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
            return str(value).strip()
    raise ValueError("id または slug がありません")


def read_flag(item: Draft, name: str) -> bool:
    value = item.get(name)
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"{name} は true / false で指定してください")
    return bool(value)


def check_url(value: object, name: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"https?://[^\s/]\S*", value):
        raise ValueError(f"{name} は HTTP(S) URL で指定してください")
    return value


def read_hashtags(value: object) -> list[str]:
    if value is None:
        return []
    tags = value.split() if isinstance(value, str) else value
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise ValueError("hashtags は文字列の配列で指定してください")
    names = ["".join(tag.split()).lstrip("#＃") for tag in tags]
    return list(dict.fromkeys(f"#{name}" for name in names if name))


def read_scheduled_date(value: object) -> str | None:
    if value is None or value == "":
        return None
    try:
        scheduled = datetime.fromisoformat(cast(str, value))
    except (TypeError, ValueError):
        raise ValueError(
            "scheduled_date は YYYY-MM-DD または ISO 8601 で指定してください"
        ) from None
    if scheduled.tzinfo is not None:
        scheduled = scheduled.astimezone(JST)
    return scheduled.date().isoformat()


def is_x_channel(item: Draft) -> bool:
    channel = item.get("channel")
    return channel is None or str(channel).strip().lower() in X_CHANNELS


def make_hub_draft(item: Draft, today: date, config: Config) -> Draft:
    """1件を検証して下書きにする。規約違反や不正な値は ValueError にする。"""
    key = item_key(item)
    text = item.get("text") or item.get("body")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text または body がありません")
    blocks = [text.strip()]
    url = check_url(item["url"], "url") if item.get("url") else None
    if url and not re.search(re.escape(url) + r"(?![\w/?&=%#.~+-])", text, re.ASCII):
        blocks.append(url)
    source_urls = item.get("source_urls") or []
    if not isinstance(source_urls, list):
        raise ValueError("source_urls は URL の配列で指定してください")
    sources = [check_url(source, "source_urls") for source in source_urls]
    tags = [
        tag
        for tag in read_hashtags(item.get("hashtags"))
        if not re.search(re.escape(tag) + r"(?!\w)", text)
    ]
    if tags:
        blocks.append(" ".join(tags))
    is_pr = read_flag(item, "is_pr")
    has_affiliate = read_flag(item, "has_affiliate")
    scheduled = read_scheduled_date(item.get("scheduled_date"))

    combined = "\n".join(blocks)
    reasons = [f"禁止表現「{phrase}」を含みます" for phrase in find_prohibited(combined)]
    sponsored = is_pr or has_affiliate or config.sponsored
    if sponsored and not has_disclosure(combined):
        reasons.append("広告・アフィリエイトなのに #PR 等の広告表記がありません")
    if reasons:
        raise ValueError("、".join(reasons))

    posts = pack_blocks(blocks)
    if sponsored and not all(has_disclosure(post) for post in posts):
        # 分割で表記のない投稿が生じないよう、表記の余白を確保して詰め直す。
        posts = [
            post if has_disclosure(post) else DISCLOSURE_PREFIX + post
            for post in pack_blocks(blocks, LIMIT - weighted_length(DISCLOSURE_PREFIX))
        ]
    meta: Draft = {
        "source": "ai_tool_hub",
        "hub_id": key,
        "url": url,
        "source_urls": sources,
        "is_pr": is_pr,
        "has_affiliate": has_affiliate,
        "scheduled_date": scheduled,
    }
    return create_draft(HUB_KIND, scheduled or today.isoformat(), key, posts, meta)


def import_items(queue_dir: Path, source: Path, today: date, config: Config) -> ImportResult:
    """検証を通った項目だけを pending で追加する。既存の下書きは状態を問わず上書きしない。"""
    existing = list_drafts(queue_dir)
    known_ids = {
        cast(Draft, draft.get("meta", {})).get("hub_id")
        for draft in existing
        if draft.get("kind") == HUB_KIND
    }
    known_posts = {tuple(posts_of(draft)) for draft in existing}
    result = ImportResult()
    for index, raw in enumerate(load_items(source), 1):
        label = f"{index}件目"
        try:
            if not isinstance(raw, dict):
                raise ValueError("項目は JSON オブジェクトにしてください")
            item = cast(Draft, raw)
            if not is_x_channel(item):
                result.other_channels += 1
                continue
            label = f"{index}件目 {item_key(item)!r}"
            draft = make_hub_draft(item, today, config)
        except ValueError as error:
            result.rejected.append((label, str(error)))
            continue
        hub_id = cast(Draft, draft["meta"])["hub_id"]
        posts = tuple(posts_of(draft))
        if hub_id in known_ids or posts in known_posts:
            result.duplicates += 1
            continue
        save_new(queue_dir, draft)
        known_ids.add(hub_id)
        known_posts.add(posts)
        result.imported.append(str(draft["id"]))
    return result


def read_radar(feed: str) -> list[Article]:
    try:
        return read_rss(feed)
    except ET.ParseError as error:
        raise ValueError("フィードを RSS として読み取れません") from error


def with_utm(url: str, config: Config, content: str) -> str:
    parts = urlsplit(url)
    query = [
        *parse_qsl(parts.query, keep_blank_values=True),
        ("utm_source", config.utm_source),
        ("utm_medium", config.utm_medium),
        ("utm_campaign", config.ai_radar_campaign),
        ("utm_content", content),
    ]
    return urlunsplit(parts._replace(query=urlencode(query)))


def make_radar_weekly(articles: list[Article], week_end: date, top: int, config: Config) -> Draft:
    selected = select_weekly(articles, week_end, top)
    if not selected:
        raise ValueError("指定週に記事がありません")
    day = week_end.isoformat()
    hook = (
        "PR\n" if config.sponsored else ""
    ) + f"【AI週刊レーダー】{day}までの7日間から、押さえておきたい{len(selected)}件。"
    topics = list(dict.fromkeys(tag for article in selected for tag in article.tags if tag))
    if topics:
        with_topics = f"{hook}\n主な話題: {'・'.join(topics[:3])}"
        hook = with_topics if weighted_length(with_topics) <= LIMIT else hook
    site_url = with_utm(config.ai_radar_url, config, day)
    posts = [
        hook,
        *(article_post(article) for article in selected),
        f"ほかの新着は ai-radar にまとめています。\n{site_url}",
    ]
    meta: Draft = {
        "source": "ai-radar",
        "article_guids": [article.guid for article in selected],
        "source_urls": [article.url for article in selected],
        "site_url": site_url,
    }
    return create_draft(
        RADAR_KIND, day, "|".join(article.guid for article in selected), posts, meta
    )
