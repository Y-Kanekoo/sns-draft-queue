"""X の重み付き文字数と投稿分割。"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterator

from ._tlds import ASCII_TLDS

LIMIT = 280
MAX_DEFANG_PASSES = 16

_HOST = (
    r"(?:(?:[^\W_](?:[^\W_]|-)*\.)+(?:xn--[A-Za-z0-9-]{1,59}|[A-Za-z]{2,63})"
    r"|(?:\d{1,3}\.){3}\d{1,3}"
    r"|\[[0-9A-Fa-f:]+\]"
    r"|[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)"
)
_PATH_CHAR = r"[A-Za-z0-9!*';:=+,.$%#\[\]\-_~@|&/]"
_BALANCED_PARENS = rf"(?!\(\))\({_PATH_CHAR}*(?:\({_PATH_CHAR}+\){_PATH_CHAR}*)*\)"
_PATH_END = rf"(?:[A-Za-z0-9=_#/+-]|{_BALANCED_PARENS})"
_NONEMPTY_PATH = rf"(?:/(?:{_PATH_CHAR}|{_BALANCED_PARENS})*{_PATH_END}|/)"
_QUERY = r"\?[A-Za-z0-9!?*'@();:&=+$/%#\[\]\-_.,~|]*[A-Za-z0-9\-_&=#/]"

URL_RE = re.compile(
    rf"https?://{_HOST}(?::\d+)?(?:{_NONEMPTY_PATH})?(?:{_QUERY})?",
    re.IGNORECASE,
)

# X はラテン拡張文字のラベルもリンク化する。× と ÷ は文字ではないので除く。
_LATIN_EXT = r"\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f"
_BARE_ASCII_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
_BARE_LABEL = rf"[A-Za-z0-9{_LATIN_EXT}](?:[A-Za-z0-9{_LATIN_EXT}-]*[A-Za-z0-9{_LATIN_EXT}])?"
# TLD 表は ASCII だけなので、最後のラベルは ASCII に限る（`t.deü` の `t.de` を見逃さない）。
# 日本語などの直後に続く `-` と `.` は、X ではドメインの開始を妨げない。
_BARE_HOST_RE = re.compile(
    rf"(?:(?<![A-Za-z0-9{_LATIN_EXT}_@＠$#＃./-])|(?<=[^\x00-\x7f{_LATIN_EXT}][-.]))"
    rf"(?:{_BARE_LABEL}\.)+{_BARE_ASCII_LABEL}"
)
_BARE_SUFFIX_RE = re.compile(rf"(?::\d+)?{_NONEMPTY_PATH}(?:{_QUERY})?")
_LEADING_BLANK_LINES_RE = re.compile(r"^(?:[^\S\n]*\n)+")


def _plain_length(part: str) -> int:
    return sum(1 if ord(char) < 128 else 2 for char in part)


def _iter_bare_domains(part: str) -> Iterator[tuple[int, int]]:
    """スキームなしドメイン候補から、実在する ASCII TLD で終わる最長範囲を返す。"""
    pos = 0
    while match := _BARE_HOST_RE.search(part, pos):
        host = match.group(0)
        labels = host.split(".")
        valid_index = -1
        for index in range(len(labels) - 1, 0, -1):
            if labels[index].lower() in ASCII_TLDS:
                valid_index = index
                break
        if valid_index == -1:
            pos = match.end()
            continue
        if valid_index == len(labels) - 1:
            suffix = _BARE_SUFFIX_RE.match(part, match.end())
            end = suffix.end() if suffix else match.end()
        else:
            prefix_len = sum(len(label) for label in labels[: valid_index + 1]) + valid_index
            end = match.start() + prefix_len
        yield match.start(), end
        pos = end


def has_auto_link(value: str) -> bool:
    """X が自動でリンクにする文字列（URL とスキームなしドメイン）を含むか調べる。"""
    return bool(URL_RE.search(value)) or any(True for _ in _iter_bare_domains(value))


def defang_bare_domains(value: str) -> str:
    """スキームなしドメインのドットを全角にし、リンクにならない表記へ変える。

    1か所を直すと、隠れていた別のドメインが新たに見つかることがあるため、
    検出が0件になるまで繰り返す。スキーム付きの URL は対象にしない。
    """
    for _ in range(MAX_DEFANG_PASSES):
        parts: list[str] = []
        cursor = 0
        for start, end in _iter_bare_domains(value):
            parts.append(value[cursor:start])
            parts.append(value[start:end].replace(".", "．"))
            cursor = end
        if not parts:
            return value
        value = "".join(parts) + value[cursor:]
    # 上限に達しても検出が残る入力では、残りのドットをすべて全角にして確実に止める。
    return value.replace(".", "．") if any(_iter_bare_domains(value)) else value


def _is_regional_indicator(char: str) -> bool:
    return 0x1F1E6 <= ord(char) <= 0x1F1FF


def _is_grapheme_extender(char: str) -> bool:
    code = ord(char)
    return (
        unicodedata.category(char) in {"Mn", "Mc", "Me"}
        or code in {0xFE0E, 0xFE0F, 0x20E3}
        or 0x1F3FB <= code <= 0x1F3FF
        or 0xE0020 <= code <= 0xE007F
    )


def _iter_graphemes(text: str) -> Iterator[str]:
    """結合文字・異体字セレクタ・肌色・国旗・ZWJ・CRLF を壊さずに書記素単位で分ける。"""
    index = 0
    length = len(text)
    while index < length:
        start = index
        char = text[index]
        index += 1
        if char == "\r" and index < length and text[index] == "\n":
            index += 1
            yield text[start:index]
            continue
        if _is_regional_indicator(char) and index < length and _is_regional_indicator(text[index]):
            index += 1
        while index < length:
            nxt = text[index]
            if _is_grapheme_extender(nxt):
                index += 1
            elif nxt == "\u200d":
                index += 1
                if index < length:
                    index += 1
            else:
                break
        yield text[start:index]


def tokenize(value: str, *, include_bare_domains: bool = False) -> list[str]:
    """URL・（cert 用）スキームなしドメイン・書記素クラスタを分割不可能な単位で返す。"""
    tokens: list[str] = []
    cursor = 0
    for match in URL_RE.finditer(value):
        gap = value[cursor : match.start()]
        if gap:
            tokens.extend(_tokenize_gap(gap, include_bare_domains=include_bare_domains))
        tokens.append(match.group(0))
        cursor = match.end()
    tail = value[cursor:]
    if tail:
        tokens.extend(_tokenize_gap(tail, include_bare_domains=include_bare_domains))
    return tokens


def _tokenize_gap(gap: str, *, include_bare_domains: bool) -> Iterator[str]:
    if not include_bare_domains:
        yield from _iter_graphemes(gap)
        return
    cursor = 0
    for start, end in _iter_bare_domains(gap):
        if start > cursor:
            yield from _iter_graphemes(gap[cursor:start])
        yield gap[start:end]
        cursor = end
    if cursor < len(gap):
        yield from _iter_graphemes(gap[cursor:])


def _gap_length(gap: str, *, include_bare_domains: bool) -> int:
    if not include_bare_domains:
        return _plain_length(gap)
    total = 0
    cursor = 0
    for start, end in _iter_bare_domains(gap):
        total += _plain_length(gap[cursor:start])
        span = gap[start:end]
        total += max(23, _plain_length(span))
        cursor = end
    return total + _plain_length(gap[cursor:])


def weighted_length(value: str, *, include_bare_domains: bool = False) -> int:
    total = 0
    cursor = 0
    # スキーム付き URL を先に確定し、スキームなしドメインはその外側の区間だけで探す。
    for match in URL_RE.finditer(value):
        total += _gap_length(
            value[cursor : match.start()], include_bare_domains=include_bare_domains
        )
        total += 23
        cursor = match.end()
    return total + _gap_length(value[cursor:], include_bare_domains=include_bare_domains)


def cert_weighted_length(value: str) -> int:
    """cert 問題向け: スキームなしドメインの自動リンクも織り込んで保守的に数える。"""
    return weighted_length(value, include_bare_domains=True)


def threads_length(value: str) -> int:
    """Threads の文字数を安全側に数える。

    Threads は絵文字を UTF-8 のバイト数で数えるため、絵文字になり得る文字と
    その修飾文字はバイト数で、それ以外は1文字として数える。常に len(value) 以上になる。
    """
    return sum(len(char.encode("utf-8")) if _may_be_emoji(char) else 1 for char in value)


def _may_be_emoji(char: str) -> bool:
    code = ord(char)
    return (
        0x10000 <= code <= 0x10FFFF
        or code in {0x200D, 0x203C, 0x2049, 0x20E3, 0x3030, 0xFE0E, 0xFE0F}
        or unicodedata.category(char) == "So"
    )


def split_text(
    value: str,
    limit: int = LIMIT,
    *,
    measure: Callable[[str], int] = weighted_length,
) -> list[str]:
    """長い文だけを URL や書記素を保ったまま境界で分割する。"""
    if measure(value) <= limit:
        return [value]
    include_bare_domains = measure is cert_weighted_length
    result: list[str] = []
    current = ""
    for token in tokenize(value, include_bare_domains=include_bare_domains):
        if measure(token) > limit:
            raise ValueError("分割できない要素が文字数上限を超えています")
        if current and measure(current + token) > limit:
            result.append(current)
            current = token
        else:
            current += token
    if current:
        result.append(current)
    return result


def pack_blocks(
    blocks: list[str],
    limit: int = LIMIT,
    *,
    measure: Callable[[str], int] = weighted_length,
) -> list[str]:
    """段落を順番に詰め、長い段落だけ文単位で分割する。"""
    units: list[str] = []
    for block in blocks:
        if not block.strip():
            continue
        # 擬似言語の字下げを保つため、実データ行の行頭空白は残しつつ空白だけの先頭行だけ除く。
        block = _LEADING_BLANK_LINES_RE.sub(
            "", block.replace("\r\n", "\n").replace("\r", "\n")
        ).rstrip()
        if measure(block) <= limit:
            units.append(block)
            continue
        sentences = re.findall(r"[^。]*。|[^。]+$", block)
        current_sentence = ""
        for sentence in sentences:
            if measure(sentence) > limit:
                if current_sentence:
                    units.append(current_sentence)
                    current_sentence = ""
                units.extend(split_text(sentence, limit, measure=measure))
            elif current_sentence and measure(current_sentence + sentence) > limit:
                units.append(current_sentence)
                current_sentence = sentence
            else:
                current_sentence += sentence
        if current_sentence:
            units.append(current_sentence)
    posts: list[str] = []
    current = ""
    for unit in units:
        # 「。」の直後の改行で分割すると、投稿が空行から始まってしまう。
        unit = _LEADING_BLANK_LINES_RE.sub("", unit).rstrip("\n")
        if not unit.strip():
            continue
        candidate = f"{current}\n{unit}" if current else unit
        if measure(candidate) <= limit:
            current = candidate
        else:
            posts.append(current)
            current = unit
    if current:
        posts.append(current)
    return posts


def validate_posts(posts: list[str]) -> None:
    if not posts or any(not post.strip() for post in posts):
        raise ValueError("投稿が空です")
    for index, post in enumerate(posts, 1):
        if weighted_length(post) > LIMIT:
            raise ValueError(f"{index}件目の投稿が280字を超えています")
