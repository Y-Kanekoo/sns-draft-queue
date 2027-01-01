"""ai_tool_hub の書き出しと ai-radar の RSS から承認待ちの下書きを作る。"""

from __future__ import annotations

import json
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from xml.parsers.expat import ExpatError

from .compliance import (
    HUB_KIND,
    RADAR_KIND,
    find_prohibited,
    has_disclosure,
    has_hashtag,
    normalize_newlines,
)
from .config import Config
from .feeds import check_url, fetch_feed, reject_dtd
from .qa import Article, article_post, parse_rss, select_weekly
from .queue import JST, Draft, create_draft, list_drafts, posts_of, save_new
from .xtext import LIMIT, pack_blocks, weighted_length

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


def read_text(item: Draft) -> str:
    for name in ("text", "body"):
        value = item.get(name)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError(f"{name} は文字列で指定してください")
        if value.strip():
            return normalize_newlines(value).strip()
    raise ValueError("text または body がありません")


def read_source_urls(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("source_urls は URL の配列で指定してください")
    return [check_url(source, "source_urls") for source in value]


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
    if channel is None:
        return True
    if not isinstance(channel, str) or not channel.strip():
        raise ValueError("channel は空でない文字列で指定してください")
    return channel.strip().lower() in X_CHANNELS


def make_hub_draft(item: Draft, today: date, config: Config) -> Draft:
    """1件を検証して下書きにする。規約違反や不正な値は ValueError にする。"""
    key = item_key(item)
    text = read_text(item)
    blocks = [text]
    raw_url = item.get("url")
    url = None if raw_url is None or raw_url == "" else check_url(raw_url, "url")
    if url and not re.search(re.escape(url) + r"(?![\w/?&=%#.~+-])", text, re.ASCII):
        blocks.append(url)
    sources = read_source_urls(item.get("source_urls"))
    tags = [tag for tag in read_hashtags(item.get("hashtags")) if not has_hashtag(text, tag)]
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
            hub_id = cast(Draft, draft["meta"])["hub_id"]
            posts = tuple(posts_of(draft))
            if hub_id in known_ids or posts in known_posts:
                result.duplicates += 1
                continue
            save_new(queue_dir, draft)
        except (ValueError, OSError) as error:
            result.rejected.append((label, str(error)))
            continue
        known_ids.add(hub_id)
        known_posts.add(posts)
        result.imported.append(str(draft["id"]))
    return result


def read_radar(feed: str) -> list[Article]:
    content = fetch_feed(feed)
    try:
        reject_dtd(content)
        parsed = parse_rss(content)
    except (ET.ParseError, ExpatError, LookupError) as error:
        raise ValueError("フィードを RSS として読み取れません") from error
    articles = []
    for article in parsed:
        try:
            url = check_url(article.url.strip(), "link")
        except ValueError as error:
            # 1件の不正で週刊全体を止めない。URL は認証情報を含み得るため表示しない。
            print(f"警告: 記事を除外しました: {article.title!r}: {error}", file=sys.stderr)
            continue
        articles.append(replace(article, url=url))
    return articles


def with_utm(url: str, config: Config, content: str) -> str:
    parts = urlsplit(check_url(url, "ai_radar.site_url"))
    utm = {
        "utm_source": config.utm_source,
        "utm_medium": config.utm_medium,
        "utm_campaign": config.ai_radar_campaign,
        "utm_content": content,
    }
    kept = [pair for pair in parse_qsl(parts.query, keep_blank_values=True) if pair[0] not in utm]
    query = [*kept, *utm.items()]
    return urlunsplit(parts._replace(query=urlencode(query)))


def make_radar_weekly(articles: list[Article], week_end: date, top: int, config: Config) -> Draft:
    selected = select_weekly(articles, week_end, top)
    if not selected:
        raise ValueError("指定週に記事がありません")
    day = week_end.isoformat()
    # 承認時は投稿ごとに広告表記を確かめるため、全投稿の先頭に付ける。
    prefix = "PR\n" if config.sponsored else ""
    hook = f"{prefix}【AI週刊レーダー】{day}までの7日間から、押さえておきたい{len(selected)}件。"
    topics = list(dict.fromkeys(tag for article in selected for tag in article.tags if tag))
    if topics:
        with_topics = f"{hook}\n主な話題: {'・'.join(topics[:3])}"
        hook = with_topics if weighted_length(with_topics) <= LIMIT else hook
    site_url = with_utm(config.ai_radar_url, config, day)
    posts = [
        hook,
        *(prefix + article_post(article, LIMIT - weighted_length(prefix)) for article in selected),
        f"{prefix}ほかの新着は ai-radar にまとめています。\n{site_url}",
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
