"""承認済みの下書きを X / Threads intent とコピー用ファイルに出力する。"""

from __future__ import annotations

from html import escape
from pathlib import Path
from urllib.parse import quote

from .compliance import NOTE_KIND
from .queue import (
    Draft,
    answer_posts_of,
    channel_of,
    meta_of,
    posts_of,
    validate_draft_id,
    verify_approval,
    write_atomic,
)


def intent_url(post: str, channel: str = "x") -> str:
    if channel == "threads":
        return f"https://www.threads.com/intent/post?text={quote(post, safe='')}"
    return f"https://x.com/intent/post?text={quote(post, safe='')}"


def publish(draft: Draft, outbox: Path, sponsored: bool = False) -> tuple[Path, Path]:
    verify_approval(draft, sponsored)
    draft_id = validate_draft_id(draft.get("id"))
    posts = posts_of(draft)
    outbox.mkdir(parents=True, exist_ok=True)
    # with_suffix は ID のドット以降を置き換え、別の下書きの出力と衝突させる。
    markdown = outbox / f"{draft_id}.md"
    html = outbox / f"{draft_id}.html"
    answers = answer_posts_of(draft)
    instruction = (
        "問題を順に投稿し、解答は最初の問題投稿へのリプ欄に投稿するか、翌日に投稿してください。"
        if answers
        else "1件目を投稿後、返信として2件目以降を順に投稿してください。"
        if len(posts) > 1
        else "リンクを開いて投稿内容を確認してください。"
    )
    if draft.get("kind") == NOTE_KIND:
        if meta_of(draft).get("cta_slot") == "reply":
            instruction += "（最終投稿がリプ欄CTAです）"
        instruction += "note 記事が公開済みか確認してから投稿してください。"
    channel = channel_of(draft)
    md_sections = [f"# {draft_id}", instruction]
    html_sections = [
        f"<!doctype html><html lang='ja'><meta charset='utf-8'><title>{escape(draft_id)}</title><body><h1>{escape(draft_id)}</h1><p>{instruction}</p>"
    ]
    for role, group in (("問題" if answers else "投稿", posts), ("解答（リプ欄/翌日用）", answers)):
        for index, post in enumerate(group, 1):
            url = intent_url(post, channel)
            md_sections.append(f"## {role} {index}\n\n{post}\n\n[投稿画面を開く]({url})")
            html_sections.append(
                f"<section><h2>{escape(role)} {index}</h2><textarea rows='8' cols='70' readonly>{escape(post)}</textarea><p><a href='{escape(url, quote=True)}' target='_blank' rel='noopener noreferrer'>投稿画面を開く</a></p></section>"
            )
    html_sections.append("</body></html>")
    write_atomic(markdown, ("\n\n".join(md_sections) + "\n").encode("utf-8"))
    write_atomic(html, ("\n".join(html_sections) + "\n").encode("utf-8"))
    return markdown, html
