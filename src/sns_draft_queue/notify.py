"""Discord Webhook 通知。"""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
from pathlib import Path

from .feeds import is_http_url
from .queue import Draft, answer_posts_of, posts_of, validate_draft_id, write_atomic
from .xtext import URL_RE, tokenize

DISCORD_LIMIT = 2000


def _discord_len(text: str) -> int:
    """UTF-16 単位長を返す（code point 数以上になるため、両方の2000上限に対して安全側）。"""
    return len(text.encode("utf-16-le")) // 2


def _is_url_token(token: str) -> bool:
    return bool(URL_RE.fullmatch(token))


def _chunk_len(tokens: list[str]) -> int:
    return sum(_discord_len(token) for token in tokens)


def _has_non_ws(tokens: list[str]) -> bool:
    return any(token.strip() for token in tokens)


def _split_oversized_token(token: str, limit: int) -> list[str]:
    parts: list[str] = []
    current = ""
    for char in token:
        if current and _discord_len(current + char) > limit:
            parts.append(current)
            current = char
        else:
            current += char
    if current:
        parts.append(current)
    return parts


def _split_section(section: str, limit: int = DISCORD_LIMIT) -> list[str]:
    """2000 UTF-16 単位を超える段落を、URL と書記素を保ちつつ空白だけの断片なしで分割する。"""
    if _discord_len(section) <= limit:
        return [section]
    expanded: list[str] = []
    for token in tokenize(section):
        if _discord_len(token) > limit:
            expanded.extend(_split_oversized_token(token, limit))
        else:
            expanded.append(token)
    chunks: list[list[str]] = []
    current: list[str] = []
    current_len = 0
    for token in expanded:
        token_len = _discord_len(token)
        if current and current_len + token_len > limit:
            chunks.append(current)
            current = [token]
            current_len = token_len
        else:
            current.append(token)
            current_len += token_len
    if current:
        chunks.append(current)

    index = 0
    while index < len(chunks):
        if _has_non_ws(chunks[index]):
            index += 1
            continue
        ws_len = _chunk_len(chunks[index])
        if index + 1 < len(chunks) and ws_len + _chunk_len(chunks[index + 1]) <= limit:
            chunks[index + 1] = chunks[index] + chunks[index + 1]
            del chunks[index]
            continue
        borrowed = False
        if index > 0:
            prev = chunks[index - 1]
            last_non_ws = next(
                (pos for pos in range(len(prev) - 1, -1, -1) if prev[pos].strip()),
                -1,
            )
            if (
                last_non_ws >= 0
                and not _is_url_token(prev[last_non_ws])
                and _has_non_ws(prev[:last_non_ws])
            ):
                tail = prev[last_non_ws:]
                if _chunk_len(tail) + ws_len <= limit:
                    chunks[index - 1] = prev[:last_non_ws]
                    chunks[index] = tail + chunks[index]
                    borrowed = True
        if not borrowed and index + 1 < len(chunks):
            nxt = chunks[index + 1]
            first_non_ws = next(
                (pos for pos, tok in enumerate(nxt) if tok.strip()),
                -1,
            )
            if (
                first_non_ws >= 0
                and not _is_url_token(nxt[first_non_ws])
                and _has_non_ws(nxt[first_non_ws + 1 :])
            ):
                head = nxt[: first_non_ws + 1]
                if ws_len + _chunk_len(head) <= limit:
                    chunks[index] = chunks[index] + head
                    chunks[index + 1] = nxt[first_non_ws + 1 :]
                    borrowed = True
        if borrowed:
            index += 1
        else:
            del chunks[index]
    return ["".join(chunk) for chunk in chunks]


def payloads(draft: Draft) -> list[dict[str, object]]:
    draft_id = validate_draft_id(draft.get("id"))
    intro = (
        f"下書き {draft_id} の承認をお願いします。\nCLI: sns-queue queue approve {draft_id}\n"
        "GitHub Actions: artifact をダウンロードし、queue import で取り込んでから確認してください。"
    )
    sections = [intro]
    label = "問題" if answer_posts_of(draft) else "投稿"
    sections.extend(f"{label} {index}: {post}" for index, post in enumerate(posts_of(draft), 1))
    sections.extend(
        f"解答 {index}（リプ欄/翌日用）: {post}"
        for index, post in enumerate(answer_posts_of(draft), 1)
    )
    messages: list[str] = []
    current = ""
    for section in sections:
        for part in _split_section(section):
            candidate = f"{current}\n\n{part}" if current else part
            if _discord_len(candidate) <= DISCORD_LIMIT:
                current = candidate
            else:
                if current:
                    messages.append(current)
                current = part
    if current:
        messages.append(current)
    return [{"content": message, "allowed_mentions": {"parse": []}} for message in messages]


def notify(draft: Draft, webhook: str | None, outbox: Path) -> list[Path]:
    data = payloads(draft)
    if not webhook:
        outbox.mkdir(parents=True, exist_ok=True)
        markdown = outbox / f"{draft['id']}.md"
        payload_json = outbox / f"{draft['id']}.json"
        write_atomic(
            markdown,
            ("\n\n".join(str(item["content"]) for item in data) + "\n").encode("utf-8"),
        )
        write_atomic(
            payload_json,
            (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )
        return [markdown, payload_json]
    cleaned = webhook.strip()
    if not cleaned.startswith("https://") or not is_http_url(cleaned):
        raise ValueError("Discord Webhook URL の形式が不正です")
    for item in data:
        body = json.dumps(item, ensure_ascii=False).encode("utf-8")
        for attempt in range(2):
            try:
                request = urllib.request.Request(
                    cleaned, data=body, headers={"Content-Type": "application/json"}, method="POST"
                )
                with urllib.request.urlopen(request, timeout=20):
                    break
            except urllib.error.HTTPError as error:
                if error.code != 429 or attempt:
                    raise ValueError(f"Discord 通知に失敗しました（HTTP {error.code}）") from None
                try:
                    details = json.loads(error.read().decode("utf-8"))
                    delay = min(max(float(details.get("retry_after", 1)), 0), 60)
                except (ValueError, TypeError):
                    delay = 1
                time.sleep(delay)
            except urllib.error.URLError:
                raise ValueError("Discord 通知に失敗しました（接続エラー）") from None
            except (http.client.HTTPException, OSError, ValueError):
                raise ValueError("Discord 通知に失敗しました") from None
    return []
