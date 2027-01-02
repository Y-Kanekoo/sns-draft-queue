"""qa-radar の RSS / SQLite から週刊下書きを作る。"""

from __future__ import annotations

import contextlib
import json
import math
import sqlite3
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from xml.parsers.expat import ExpatError
from zoneinfo import ZoneInfo

from .config import Config
from .feeds import check_url, fetch_feed, reject_dtd
from .queue import PLACEHOLDER, Draft, create_draft
from .xtext import LIMIT, tokenize, weighted_length

JST = ZoneInfo("Asia/Tokyo")


@dataclass(frozen=True)
class Article:
    guid: str
    title: str
    url: str
    source: str
    published: datetime
    language: str = ""
    tags: tuple[str, ...] = ()


def read_rss(feed: str) -> list[Article]:
    content = fetch_feed(feed)
    try:
        reject_dtd(content)
        parsed = parse_rss(content)
    except (ET.ParseError, ExpatError, LookupError) as error:
        raise ValueError("フィードを RSS として読み取れません") from error
    articles: list[Article] = []
    for article in parsed:
        try:
            url = check_url(article.url.strip(), "link")
        except ValueError as error:
            # 1件の不正で週刊全体を止めない。URL は認証情報を含み得るため表示しない。
            print(f"警告: 記事を除外しました: {article.title!r}: {error}", file=sys.stderr)
            continue
        articles.append(replace(article, url=url))
    return articles


def parse_rss(content: bytes) -> list[Article]:
    root = ET.fromstring(content)
    articles = []
    for item in root.findall("./channel/item"):
        description = item.findtext("description", "")
        source = next(
            (
                line.removeprefix("出所:").strip()
                for line in reversed(description.splitlines())
                if line.strip().startswith("出所:")
            ),
            "不明",
        )
        try:
            published = parsedate_to_datetime(item.findtext("pubDate", ""))
            if published.tzinfo is None:
                published = published.replace(tzinfo=JST)
            published.astimezone(JST)
        except (TypeError, ValueError, OverflowError, OSError):
            raise ValueError("フィードの記事日時（pubDate）を読み取れません") from None
        title = item.findtext("title", "")
        articles.append(
            Article(
                item.findtext("guid", "") or item.findtext("link", ""),
                title,
                item.findtext("link", ""),
                source,
                published,
                "ja" if any("\u3040" <= char <= "\u9fff" for char in title) else "en",
                tuple(category.text or "" for category in item.findall("category")),
            )
        )
    return articles


def _parse_timestamp(value: object) -> datetime:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("DB の記事日時（published_at）が不正です")
    try:
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError("DB の記事日時（published_at）が不正です")
            timestamp = int(value)
        elif isinstance(value, str):
            timestamp = int(value)
        else:
            timestamp = value
        return datetime.fromtimestamp(timestamp, JST)
    except (TypeError, ValueError, OverflowError, OSError):
        raise ValueError("DB の記事日時（published_at）が不正です") from None


def _parse_tags(value: object) -> tuple[str, ...]:
    if not isinstance(value, str):
        raise ValueError("DB の tags_json が不正です")
    try:
        parsed = json.loads(value)
    except ValueError:
        raise ValueError("DB の tags_json が不正です") from None
    if not isinstance(parsed, list) or not all(isinstance(tag, str) for tag in parsed):
        raise ValueError("DB の tags_json は文字列の JSON 配列にしてください")
    return tuple(parsed)


def read_db(path: Path) -> list[Article]:
    if not path.is_file():
        raise ValueError(f"SQLite ファイルが見つかりません: {path}")
    uri = f"{path.resolve().as_uri()}?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as connection:
            rows = connection.execute(
                "SELECT a.guid, a.title, a.url, s.name, a.published_at, s.language, a.tags_json "
                "FROM articles a JOIN sources s ON a.source_id = s.id"
            ).fetchall()
    except sqlite3.Error as error:
        raise ValueError(f"SQLite を読み取れません: {path}") from error
    articles: list[Article] = []
    for guid, title, url, source, timestamp, language, tags in rows:
        published = _parse_timestamp(timestamp)
        parsed_tags = _parse_tags(tags)
        title_text = str(title)
        try:
            checked_url = check_url(url.strip() if isinstance(url, str) else url, "link")
        except ValueError as error:
            print(f"警告: 記事を除外しました: {title_text!r}: {error}", file=sys.stderr)
            continue
        articles.append(
            Article(
                str(guid),
                title_text,
                checked_url,
                str(source),
                published,
                str(language),
                parsed_tags,
            )
        )
    return articles


def _published_jst(article: Article) -> datetime:
    try:
        return article.published.astimezone(JST)
    except (TypeError, ValueError, OverflowError, OSError):
        raise ValueError(f"記事の日時が不正です: {article.guid}") from None


def select_weekly(articles: list[Article], week_end: date, top: int) -> list[Article]:
    if top < 1:
        raise ValueError("--top は1以上にしてください")
    start = week_end - timedelta(days=6)
    eligible = [
        article for article in articles if start <= _published_jst(article).date() <= week_end
    ]
    eligible.sort(key=lambda a: (a.published, a.guid), reverse=True)
    selected: list[Article] = []
    source_counts: dict[str, int] = {}
    tag_counts: dict[str, int] = {}
    while eligible and len(selected) < top:
        candidates = [a for a in eligible if source_counts.get(a.source, 0) < 2]
        if not candidates:
            break

        def score(article: Article) -> tuple[int, int, int, str]:
            language_bonus = 2 if article.language == "ja" else 0
            if (
                article.language != "ja"
                and selected
                and all(item.language == "ja" for item in selected)
            ):
                language_bonus = 3
            tag_penalty = sum(tag_counts.get(tag, 0) for tag in article.tags)
            return (
                language_bonus,
                -source_counts.get(article.source, 0) - tag_penalty,
                int(article.published.timestamp()),
                article.guid,
            )

        chosen = max(candidates, key=score)
        selected.append(chosen)
        source_counts[chosen.source] = source_counts.get(chosen.source, 0) + 1
        for tag in chosen.tags:
            tag_counts[tag] = tag_counts.get(tag, 0) + 1
        eligible.remove(chosen)
    return selected


def article_post(article: Article, limit: int = LIMIT) -> str:
    """記事1件を、出所・リンク・見解欄を残したまま1投稿に収める。"""
    suffix = f"\n出所: {article.source}\n{article.url}\nひとこと:{PLACEHOLDER}"
    title = article.title
    if weighted_length(title + suffix) > limit:
        budget = limit - weighted_length(suffix) - weighted_length("…")
        title = ""
        for token in tokenize(article.title):
            if weighted_length(title + token) > budget:
                break
            title += token
        title += "…"
    post = title + suffix
    if weighted_length(post) > limit:
        raise ValueError(f"出所とリンクが1投稿に収まりません: {article.guid}")
    return post


def make_weekly(articles: list[Article], week_end: date, top: int, config: Config) -> Draft:
    rss_url = check_url(config.rss_url, "qa.rss_url")
    selected = select_weekly(articles, week_end, top)
    if not selected:
        raise ValueError("指定週に記事がありません")
    prefix = "PR\n" if config.sponsored else ""
    topics = list(dict.fromkeys(tag for article in selected for tag in article.tags if tag))
    focus = "・".join(topics[:2]) if topics else selected[0].title
    intro = (
        prefix
        + f"【QA週刊ダイジェスト】{week_end.isoformat()}までの7日間。"
        + f"注目記事{len(selected)}件。主な話題: {focus}。"
    )
    if weighted_length(intro) > 280:
        intro = (
            prefix
            + f"【QA週刊ダイジェスト】{week_end.isoformat()}までの7日間。注目記事{len(selected)}件。主な話題: QAの新着記事。"
        )
    posts = [intro, *(article_post(article) for article in selected)]
    posts.append(f"qa-radar の RSS: {rss_url}")
    metadata: Draft = {
        "article_guids": [article.guid for article in selected],
        "note_markdown": "# QA週刊ダイジェスト\n\n"
        + "\n\n".join(
            f"## {article.title}\n\n出所: {article.source}\n\n{article.url}\n\nひとこと:{PLACEHOLDER}"
            for article in selected
        )
        + f"\n\nRSS: {rss_url}\n",
    }
    return create_draft(
        "qa", week_end.isoformat(), "|".join(article.guid for article in selected), posts, metadata
    )
