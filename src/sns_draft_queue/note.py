"""note の改稿済み記事（revised.md）から、X / Threads のティーザーを作る。

公開してよい範囲だけを使うため、判断に迷う記事は下書きにせずエラーにする。
"""

from __future__ import annotations

import re
import sys
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .compliance import CTA_SLOTS, NOTE_CHANNELS, NOTE_KIND, check_approval, has_disclosure
from .config import Config
from .feeds import check_url
from .queue import (
    NOTE_URL_PLACEHOLDER,
    Draft,
    create_draft,
    list_drafts,
    meta_of,
    posts_of,
    validate_content,
)
from .xtext import (
    LIMIT,
    URL_RE,
    cert_weighted_length,
    defang_bare_domains,
    has_auto_link,
    tokenize,
)

ARTICLE_NAME = "revised.md"
MAX_ARTICLE_BYTES = 5 * 1024 * 1024
HOOK_STYLES = ("problem", "number", "checklist")
HASHTAGS = "#note #AI活用"
PR_PREFIX = "PR\n"
# 結論の箇条書きがこの件数に満たなければ、ほかの節から補う。
MIN_TAKEAWAYS = 3
# 要点として保持する上限。4件目以降は number フックの候補にだけ使う。
TAKEAWAY_CAP = 6
TAKEAWAY_POSTS = 3
CHECKLIST_ITEMS = 3
TITLE_BUDGET = 96

SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
ARTICLE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")
HEADER_FIELD_RE = re.compile(r"(?:[-*+]\s+)?(記事ID|(?:想定)?価格)\s*[:：]\s*(.*)")
# 「一部無料」や「無料→980円」を無料と誤認しないよう、表記の全体が一致するものだけを認める。
FREE_PRICE_RE = re.compile(
    r"無料(?:\(0円(?:[、,]\s*(?:全文(?:無料)?(?:で)?公開|全文無料))?\))?",
)
PAYWALL_BOUNDARY_RE = re.compile(r"^[―—─\-=＝]{2,}\s*ここから(?:先は?)?有料.*$")
# 罫線の種類や装飾が違う境界線。単独では境界と認めず、切断位置を早める判断にだけ使う。
LOOSE_BOUNDARY_RE = re.compile(r"^[\W_ー]*ここから(?:先)?は?[\s、]*有料")
NUMERIC_UNIT_RE = re.compile(
    r"\d+(?:[.,]\d+)*\s*(?:円|ドル|ユーロ|%|％|万|億|件|個|本|社|種|倍|時間|分|秒|日|か月|ヶ月|年"
    r"|GB|GiB|MB|kB|TB|M|K|トークン|スター|回|人|席|コア|vCPU|つ|選|段)"
)

CONCLUSION_TITLES = ("先に結論", "この記事の結論", "結論", "まとめ")
EXCLUDED_TITLES = ("確認した範囲", "出典", "次回の予告", "参考", "参考文献")
# どの記事にもある見出し。チェックリストでは、記事固有の見出しを優先する。
GENERIC_TITLES = frozenset(
    {"何が起きたか", "なぜ話題なのか", "自分に関係あるか", "実際に試す手順", "注意点"}
)
GREETING = "カピバラのAI便りです"

_DISCLOSURE_MARKER_RE = re.compile(r"【\s*(?:広告表記|広告|PR|プロモーション)\s*】", re.IGNORECASE)
_AD_TERM = (
    r"(?:アフィリエイト(?:広告|リンク)?|広告|PR|企業からの依頼(?:\(PR\))?|企業案件|プロモーション)"
)
# 広告がないと言い切る既知の文。余分な語が1つでもあれば一致せず、広告ありとして扱う。
DENIAL_RE = re.compile(
    r"(?:"
    r"(?:(?:この|本|当)記事に(?:は)?、?)?"
    r"(?:[0-9]{4}年[0-9]{1,2}月(?:[0-9]{1,2}日)?(?:時点)?で(?:は)?、?)?"
    rf"{_AD_TERM}(?:(?:や|・|、|と|および|または){_AD_TERM})*(?:は|を|も)?(?:一切)?"
    r"(?:含まれていません|含まれておりません|含まれません|含みません|含んでいません|ありません|なし)"
    r"|なし|ありません"
    r")。?",
    re.IGNORECASE,
)
_AFFIRMED_RE = re.compile(
    r"(?:アフィリエイト|プロモーション)[^。]{0,40}"
    r"(?:含みます|含まれます|含んでいます|含まれています|利用しています|使用しています|参加しています)"
)

_FENCE_RE = re.compile(r"\s*(`{3,}|~{3,})(.*)")
_HEADING_RE = re.compile(r"\s{0,3}(?:(#)\s+|(#{2,6})\s*)(.+)")
_BOLD_LINE_RE = re.compile(r"\s*\*\*([^*]+)\*\*\s*[:：]?\s*")
_BULLET_RE = re.compile(r"(\s*)[-*+]\s+(?:\[[ xX]\]\s+)?(.*)")
_SKIPPED_LINE_RE = re.compile(
    r"\s*(?:\||>|[0-9]+[.)]\s|\[[^\]]{1,200}\]:|(?:[-*_]\s*){3,}$|[□☐☑✅])"
)
# リンク先は、1段までの括弧（Wikipedia の URL など）を含められる。
_TARGET = r"\((?:[^()]|\([^()]{0,500}\)){0,2000}\)"
_IMAGE_RE = re.compile(rf"!\[[^\[\]]{{0,500}}\]{_TARGET}")
_LINK_RE = re.compile(rf"\[([^\[\]]{{1,500}})\]{_TARGET}")
_REFERENCE_RE = re.compile(r"\[([^\[\]]{1,500})\]\[[^\[\]]{0,200}\]")
_FOOTNOTE_RE = re.compile(r"\[\^[^\[\]]{1,100}\]")
_CODE_SPAN_RE = re.compile(r"(`{1,2})([^`]{1,1000})\1")
_TAG_RE = re.compile(r"</?[A-Za-z][^<>]{0,500}>")
_RAW_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]{1,20}://[^\s<>（）「」、。]*")
_ITALIC_RE = re.compile(r"(?<![A-Za-z0-9*])\*([^*\s](?:[^*]{0,300}[^*\s])?)\*(?![A-Za-z0-9*])")
_EMPTY_BRACKETS_RE = re.compile(r"<\s*>|\(\s*\)|（\s*）|「\s*」|【\s*】|\[\s*\]")
_NUMBERING_RE = re.compile(r"[0-9]+\s*[.．)）]\s*")
_LEADING_LABEL_RE = re.compile(r"【([^】]{1,40})】\s*")
_BRACKETS = {"（": "）", "(": ")", "「": "」", "『": "』", "【": "】", "［": "］", "[": "]"}


@dataclass(frozen=True)
class ParsedNoteArticle:
    """公開してよい範囲だけから取り出した記事の情報。"""

    slug: str
    article_id: str
    title: str
    lead: str
    takeaways: tuple[str, ...]
    h2_highlights: tuple[str, ...]
    h3_highlights: tuple[str, ...]
    is_free: bool
    has_affiliate: bool


@dataclass(frozen=True)
class _Block:
    kind: str  # heading / bullet / paragraph
    text: str
    level: int = 0


# --- 記事ファイルの特定と読み込み --------------------------------------------


def _articles_root(source: Path) -> Path:
    nested = source / "articles"
    if nested.is_symlink():
        raise ValueError("articles ディレクトリにシンボリックリンクは使えません")
    root = nested if nested.is_dir() else source
    if not root.is_dir():
        raise ValueError(f"記事のディレクトリが見つかりません: {source}")
    return root


def _check_article_file(directory: Path, root: Path) -> Path:
    """記事のファイルが、想定したディレクトリの中にある実体であることを確かめる。"""
    if not SLUG_RE.fullmatch(directory.name):
        raise ValueError("記事のディレクトリ名は英数字と . _ - だけにしてください")
    path = directory / ARTICLE_NAME
    if directory.is_symlink() or path.is_symlink():
        raise ValueError(f"記事にシンボリックリンクは使えません: {directory.name}")
    if not path.is_file():
        raise ValueError(f"{ARTICLE_NAME} が見つかりません: {directory.name}")
    if root.resolve() not in path.resolve().parents:
        raise ValueError(f"記事が参照元ディレクトリの外にあります: {directory.name}")
    return path


def resolve_article_path(article: str, source: Path | None = None) -> Path:
    """パス・スラッグ・記事番号から、読み込む revised.md を1つに決める。"""
    if not article or not article.isprintable():
        raise ValueError("--article に空の値や、改行などの制御文字は使えません")
    given = Path(article)
    if given.is_symlink():
        raise ValueError("記事にシンボリックリンクは使えません")
    if given.is_file() or given.is_dir():
        if given.is_file() and given.name != ARTICLE_NAME:
            raise ValueError(f"記事のファイルは {ARTICLE_NAME} だけを指定できます: {given.name}")
        # 相対パスの `revised.md` でも、親ディレクトリ名をスラッグとして使えるようにする。
        directory = given.absolute().parent if given.is_file() else given.absolute()
        root = directory.parent if source is None else _articles_root(source)
        return _check_article_file(directory, root)
    if not SLUG_RE.fullmatch(article):
        raise ValueError(f"記事が見つかりません。{ARTICLE_NAME} のパスかスラッグを指定してください")
    if source is None:
        raise ValueError("スラッグや記事番号で指定するときは --source が必要です")
    root = _articles_root(source)
    names = sorted(path.name for path in root.iterdir() if path.is_dir())
    matches = [name for name in names if name == article] or [
        name for name in names if name.startswith(f"{article}-")
    ]
    if not matches:
        raise ValueError(f"記事が見つかりません: {article}")
    if len(matches) > 1:
        raise ValueError(f"記事を1つに決められません: {', '.join(matches)}")
    return _check_article_file(root / matches[0], root)


def read_article(path: Path) -> str:
    with path.open("rb") as stream:
        raw = stream.read(MAX_ARTICLE_BYTES + 1)
    if len(raw) > MAX_ARTICLE_BYTES:
        raise ValueError(f"記事が上限の {MAX_ARTICLE_BYTES // 1024 // 1024} MiB を超えています")
    try:
        # BOM を残すと、先頭行が `---` かどうかの検査をすり抜ける。
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError(f"記事を UTF-8 として読み取れません: {path.parent.name}") from None


# --- 記事の解析 --------------------------------------------------------------


def _strip_comments(text: str) -> str:
    """HTML コメントを除く。閉じていなければ、どこまでがメモか決められないため拒否する。"""
    parts: list[str] = []
    cursor = 0
    while (start := text.find("<!--", cursor)) != -1:
        end = text.find("-->", start + 4)
        if end == -1:
            raise ValueError("HTML コメントが閉じられていません")
        parts.append(text[cursor:start])
        # 前後の行がつながって別の意味にならないよう、改行は残す。
        parts.append("\n" if "\n" in text[start:end] else "")
        cursor = end + 3
    return "".join(parts) + text[cursor:]


def _mark_fences(lines: list[str]) -> list[bool]:
    """各行がコードフェンスの中か（開始行と終了行を含む）を返す。未閉鎖なら末尾まで中とみなす。"""
    marks: list[bool] = []
    fence = ""
    for line in lines:
        match = _FENCE_RE.fullmatch(line)
        if fence:
            marks.append(True)
            if (
                match
                and match[1][0] == fence[0]
                and len(match[1]) >= len(fence)
                and not match[2].strip()
            ):
                fence = ""
        elif match and not (match[1][0] == "`" and "`" in match[2]):
            fence = match[1]
            marks.append(True)
        else:
            marks.append(False)
    return marks


def _plain_line(line: str) -> str:
    """見えない文字と前後の装飾を除き、境界線や広告表記の比較に使う。"""
    visible = "".join(char for char in line if unicodedata.category(char) not in {"Cf", "Cc"})
    return visible.strip("*_># \t\u3000")


def _reject_frontmatter(text: str) -> None:
    first = next((line for line in text.splitlines() if _plain_line(line)), "")
    if _plain_line(first) == "---":
        raise ValueError("YAML frontmatter で始まる記事は読み取れません")


def _cut_at_paywall(body: list[str], fenced: list[bool], is_free: bool) -> list[str]:
    """有料部分を含まない範囲の行だけを返す。"""
    plain = [_plain_line(line) for line in body]
    strict = [index for index, line in enumerate(plain) if PAYWALL_BOUNDARY_RE.fullmatch(line)]
    loose = [index for index, line in enumerate(plain) if LOOSE_BOUNDARY_RE.match(line)]
    if is_free:
        if any(not fenced[index] for index in (*strict, *loose)):
            raise ValueError("無料の記事に有料エリアの境界線があります")
        return body
    if all(fenced[index] for index in strict):
        raise ValueError("有料記事に有料エリアの境界線が見つかりません")
    # 複数の候補があれば最も早い位置で切り、有料部分を含めない側に倒す。
    return body[: min(*strict, *loose)]


def detect_affiliate(body: list[str], fenced: list[bool]) -> bool:
    """広告がないと明記されていると確認できたときだけ False を返す。

    表記は有料部分にあることもあるため、記事の全文を渡す。返すのは真偽値だけなので、
    有料部分の文面が投稿に混ざることはない。
    """
    normalized = [
        "".join(unicodedata.normalize("NFKC", _plain_line(line)).split()) for line in body
    ]
    denied = False
    index = 0
    while index < len(normalized):
        line = normalized[index]
        marker = _DISCLOSURE_MARKER_RE.search(line)
        if not marker:
            # 括弧のない表記（#PR や「アフィリエイトリンクを含みます」）も広告ありとみなす。
            if has_disclosure(body[index]) or _AFFIRMED_RE.search(line):
                return True
            index += 1
            continue
        # 表記の続きが次の行にあることも考え、段落全体を1つの文として照合する。
        end = index
        while end < len(normalized) and normalized[end]:
            end += 1
        statement = "".join(normalized[index:end])[marker.end() :].strip("*_")
        if marker.start() != 0 or not DENIAL_RE.fullmatch(statement):
            return True
        denied = denied or not fenced[index]
        index = end
    return not denied


def _clean_inline(text: str) -> str:
    """Markdown の記法・URL・制御文字を除き、投稿に使える1行の文にする。"""
    spans: list[str] = []

    def keep_code(match: re.Match[str]) -> str:
        # コードの中の記号は装飾ではないため、ほかの置換が終わるまで退避する。
        spans.append(match[2].strip())
        return f"\x00{len(spans) - 1}\x00"

    text = _CODE_SPAN_RE.sub(keep_code, text.replace("\x00", ""))
    text = _FOOTNOTE_RE.sub("", _IMAGE_RE.sub("", text))
    text = _REFERENCE_RE.sub(r"\1", _LINK_RE.sub(r"\1", text))
    text = _TAG_RE.sub("", _RAW_URL_RE.sub("", text))
    text = _ITALIC_RE.sub(r"\1", text.replace("**", "").replace("~~", ""))
    text = text.replace("`", "")
    text = re.sub(r"\x00([0-9]+)\x00", lambda match: spans[int(match[1])], text)
    text = URL_RE.sub("", _RAW_URL_RE.sub("", text))
    text = "".join(
        char
        for char in text.replace("\t", " ")
        if char == "\u200d" or unicodedata.category(char) not in {"Cc", "Cf", "Zl", "Zp"}
    )
    return " ".join(_EMPTY_BRACKETS_RE.sub("", text).split())


def _heading_text(raw: str) -> str:
    """見出しの末尾にある閉じの # を除く。「C#」のように語に付く # は残す。"""
    text = raw.rstrip()
    core = text.rstrip("#")
    return core.rstrip() if not core or core[-1].isspace() else text


def _join(left: str, right: str) -> str:
    """折り返された行をつなぐ。英数字どうしが接する場合だけ空白を入れる。"""
    spaced = left[-1:].isascii() and right[:1].isascii()
    return f"{left} {right}" if left and right and spaced else left + right


def _iter_blocks(lines: list[str]) -> Iterator[_Block]:
    """見出し・最上位の箇条書き・段落を順に返す。表・引用・番号付き手順・コードは除く。"""
    kind = ""
    text = ""
    list_indent = -1
    for line, fenced in zip([*lines, ""], [*_mark_fences(lines), False], strict=True):
        blank = fenced or not line.strip()
        heading = None if blank else _HEADING_RE.fullmatch(line)
        bold = None if blank else _BOLD_LINE_RE.fullmatch(line)
        skipped = None if blank else _SKIPPED_LINE_RE.match(line)
        bullet = None if blank else _BULLET_RE.fullmatch(line)
        if not (blank or heading or bold or skipped or bullet) and kind:
            # 箇条書きや段落の途中で折り返された行。
            if kind != "skipped":
                text = _join(text, line.strip())
            continue
        if kind in {"bullet", "paragraph"} and (cleaned := _clean_inline(text)):
            yield _Block(kind, cleaned)
        kind = ""
        if blank:
            continue
        if heading:
            list_indent = -1
            level = len(heading[1] or heading[2])
            yield _Block("heading", _clean_inline(_heading_text(heading[3])), level)
        elif bold:
            # 太字だけの行は、見出しの代わりに使われている。
            list_indent = -1
            yield _Block("heading", _clean_inline(bold[1]), 7)
        elif skipped:
            kind = "skipped"
        elif bullet:
            indent = len(bullet[1].expandtabs(4))
            if 0 <= list_indent < indent - 1:
                kind = "skipped"  # 入れ子の項目は、親がないと意味が通らない。
            else:
                kind, text, list_indent = "bullet", bullet[2], indent
        elif not line.startswith(("    ", "\t")):
            # 4文字以上の字下げは、コードか入れ子の項目の続きなので使わない。
            kind, text, list_indent = "paragraph", line.strip(), -1


def _is_titled(text: str, names: tuple[str, ...]) -> bool:
    return any(
        text == name or (text.startswith(name) and text[len(name)] in "：:（(｜| 　")
        for name in names
    )


def _parse_header(header: list[str]) -> tuple[str, str, bool]:
    """ヘッダから題名・記事番号・無料かどうかだけを取り出し、編集メモは捨てる。"""
    title = ""
    article_id = ""
    prices: list[str] = []
    for line in header:
        if PAYWALL_BOUNDARY_RE.fullmatch(_plain_line(line)):
            raise ValueError("ヘッダと本文を分ける --- がありません")
        if not title and (match := re.fullmatch(r"#\s+(.+)", line.strip())):
            cleaned = _clean_inline(_heading_text(match[1]))
            # 投稿では見出しに【】を使うため、題名の先頭の【】は外す。
            title = re.sub(rf"^{_LEADING_LABEL_RE.pattern}", r"\1・", cleaned)
        elif match := HEADER_FIELD_RE.fullmatch(line.strip()):
            if match[1] == "記事ID":
                article_id = article_id or match[2].strip()
            else:
                prices.append(match[2])
    if not title:
        raise ValueError("記事のヘッダに題名（# ...）がありません")
    if not prices:
        raise ValueError("記事のヘッダに価格がありません")
    if len(prices) > 1:
        raise ValueError("記事のヘッダに価格が複数あります")
    price = unicodedata.normalize("NFKC", prices[0]).strip()
    return title, article_id, FREE_PRICE_RE.fullmatch(price) is not None


def parse_article(text: str, slug: str) -> ParsedNoteArticle:
    """記事を解析する。公開範囲を確定できなければ ValueError にする。"""
    _reject_frontmatter(text)
    text = _strip_comments(text)
    # コメントで先頭行を隠した frontmatter も拒否する。
    _reject_frontmatter(text)
    # U+2028 なども行区切りとして扱い、境界線を行の途中に隠せないようにする。
    lines = text.splitlines()
    divider = next((index for index, line in enumerate(lines) if line.strip() == "---"), None)
    if divider is None:
        raise ValueError("ヘッダと本文を分ける --- がありません")
    title, article_id, is_free = _parse_header(lines[:divider])
    body = lines[divider + 1 :]
    fenced = _mark_fences(body)
    has_affiliate = detect_affiliate(body, fenced)
    # ここから先は公開部分だけを扱う。
    public = _cut_at_paywall(body, fenced, is_free)

    lead = ""
    conclusions: list[str] = []
    bullets: list[str] = []
    paragraphs: list[str] = []
    highlights: dict[int, list[str]] = {2: [], 3: []}
    seen_heading = False
    in_conclusion = False
    excluded_level = 0
    for block in _iter_blocks(public):
        if block.kind == "heading":
            seen_heading = True
            # 除外する節の中の小見出しも、同じ階層以上の見出しが来るまで除外を続ける。
            if excluded_level and block.level > excluded_level:
                continue
            numbering = _NUMBERING_RE.match(block.text)
            name = block.text[numbering.end() :] if numbering else block.text
            in_conclusion = _is_titled(name, CONCLUSION_TITLES)
            excluded_level = block.level if _is_titled(name, EXCLUDED_TITLES) else 0
            if name and block.level in highlights and not in_conclusion and not excluded_level:
                highlights[block.level].append(name)
        elif excluded_level:
            continue
        elif block.kind == "bullet":
            (conclusions if in_conclusion else bullets).append(block.text)
        elif not block.text.startswith(("【", GREETING)):
            if seen_heading:
                paragraphs.append(block.text)
            else:
                lead = lead or block.text

    takeaways = list(dict.fromkeys(conclusions))
    # 結論が3件に満たない記事は、箇条書き、段落の順に、記事に出てくる順で上限まで補う。
    for extra in (bullets, paragraphs):
        if len(takeaways) < MIN_TAKEAWAYS:
            takeaways = list(dict.fromkeys([*takeaways, *extra]))
    if not takeaways:
        raise ValueError("記事の公開部分から要点を取り出せません")
    return ParsedNoteArticle(
        slug=slug,
        article_id=article_id if ARTICLE_ID_RE.fullmatch(article_id) else slug.split("-")[0],
        title=title,
        lead=lead or next(iter(paragraphs), ""),
        takeaways=tuple(takeaways[:TAKEAWAY_CAP]),
        h2_highlights=tuple(dict.fromkeys(highlights[2])),
        h3_highlights=tuple(dict.fromkeys(highlights[3])),
        is_free=is_free,
        has_affiliate=has_affiliate,
    )


def load_article(path: Path) -> ParsedNoteArticle:
    slug = path.parent.name
    text = read_article(path)
    try:
        return parse_article(text, slug)
    except ValueError as error:
        raise ValueError(f"記事を読み取れません: {slug}: {error}") from None


def discover_articles(source: Path) -> list[Path]:
    """記事として扱える revised.md を、スラッグの昇順で返す。"""
    root = _articles_root(source)
    return [
        _check_article_file(directory, root)
        for directory in sorted(root.iterdir(), key=lambda path: path.name)
        if SLUG_RE.fullmatch(directory.name)
        and directory.is_dir()
        and not directory.is_symlink()
        and (directory / ARTICLE_NAME).is_file()
        and not (directory / ARTICLE_NAME).is_symlink()
    ]


# --- 投稿文の組み立て --------------------------------------------------------


def _split_sentences(text: str) -> list[str]:
    """括弧の外にある句点で文を分ける。"""
    sentences: list[str] = []
    closers: list[str] = []
    start = 0
    for index, char in enumerate(text):
        if char in _BRACKETS:
            closers.append(_BRACKETS[char])
        elif closers and char == closers[-1]:
            closers.pop()
        elif char in "。！？" and not closers:
            sentences.append(text[start : index + 1])
            start = index + 1
    if text[start:].strip():
        sentences.append(text[start:])
    return sentences


def _close_cut(text: str) -> str:
    """途中で切った文に、対応の取れない開き括弧を残さず省略記号を付ける。"""
    opened: list[tuple[int, str]] = []
    for index, char in enumerate(text):
        if char in _BRACKETS:
            opened.append((index, _BRACKETS[char]))
        elif opened and char == opened[-1][1]:
            opened.pop()
    if opened and opened[0][0] > len(text) // 3:
        return text[: opened[0][0]].rstrip("、・ ") + "…"
    return text.rstrip("、・ ") + "…" + "".join(closer for _, closer in reversed(opened))


def _shorten(text: str, budget: int) -> str:
    if cert_weighted_length(text) <= budget:
        return text
    sentences = _split_sentences(text)
    kept = ""
    for sentence in sentences:
        if cert_weighted_length(kept + sentence) > budget - 2:
            break
        kept += sentence
    if kept.strip():
        return kept.rstrip() + "…"
    tokens: list[str] = []
    for token in tokenize(sentences[0], include_bare_domains=True):
        if cert_weighted_length("".join([*tokens, token])) > budget - 2:
            break
        tokens.append(token)
    # 読点で切れるなら、単語の途中より読みやすい読点で切る。
    comma = max((index for index, token in enumerate(tokens) if token == "、"), default=0)
    if comma > len(tokens) // 2:
        del tokens[comma:]
    while tokens:
        candidate = _close_cut("".join(tokens))
        if cert_weighted_length(candidate) <= budget:
            return candidate
        tokens.pop()
    raise ValueError("投稿に収まる長さへ要約できません")


def _condense_text(text: str, budget: int) -> str:
    """先頭から連続する文だけを残し、省略したときは必ず末尾に … を付ける。"""
    # 1文字は必ず1以上に数えるため、上限の数倍より後ろは結果に影響しない。
    text = defang_bare_domains(text[: LIMIT * 4])
    for width in range(budget, 2, -1):
        # 切った位置で新しいドメインが現れることがあるため、無害化した後の長さで確かめる。
        candidate = defang_bare_domains(_shorten(text, width))
        if cert_weighted_length(candidate) <= budget:
            return candidate
    raise ValueError("投稿に収まる長さへ要約できません")


def _fit(prefix: str, text: str, suffix: str) -> str:
    budget = LIMIT - cert_weighted_length(prefix) - cert_weighted_length(suffix)
    return prefix + _condense_text(text, budget) + suffix


def _checklist_items(article: ParsedNoteArticle) -> list[str]:
    headings = [*article.h2_highlights, *article.h3_highlights]
    specific = [heading for heading in headings if heading not in GENERIC_TITLES]
    return list(dict.fromkeys([*specific, *headings]))[:CHECKLIST_ITEMS]


def _numeric_index(takeaways: tuple[str, ...]) -> int | None:
    """数値を含む要点の位置を返す。本文の投稿に使わない4件目以降を先に探す。"""
    indexes = range(len(takeaways))
    order = [*indexes[TAKEAWAY_POSTS:], *indexes[:TAKEAWAY_POSTS]]
    return next((index for index in order if NUMERIC_UNIT_RE.search(takeaways[index])), None)


def hook_error(article: ParsedNoteArticle, hook_style: str) -> str | None:
    """このフックを作れない理由を返す。作れるなら None。"""
    if hook_style == "number":
        if _numeric_index(article.takeaways) is None:
            return "数値を含む要点がないため、number フックを作れません"
        if len(article.takeaways) < 2:
            return "要点が1件しかないため、number フックを作れません"
    if hook_style == "checklist" and not _checklist_items(article):
        return "見出しがないため、checklist フックを作れません"
    return None


def build_posts(
    article: ParsedNoteArticle,
    hook_style: str,
    cta_slot: str,
    note_url: str | None = None,
    sponsored: bool = False,
) -> list[str]:
    """フック・要点・CTA の順に投稿文を組み立てる。文面は投稿先によらず同じ。"""
    if error := hook_error(article, hook_style):
        raise ValueError(error)
    pr = PR_PREFIX if article.has_affiliate or sponsored else ""
    takeaways = list(article.takeaways)
    numeric = ""
    if hook_style == "number" and (index := _numeric_index(article.takeaways)) is not None:
        # フックに使った要点は、本文の投稿で繰り返さない。
        numeric = takeaways.pop(index)
    takeaways = takeaways[:TAKEAWAY_POSTS]
    total = 1 + len(takeaways) + (cta_slot != "none")
    title = _condense_text(article.title, TITLE_BUDGET)
    page = f"\n（1/{total}）"
    if hook_style == "number":
        hook = _fit(f"{pr}【数字で確認】{title}\n", numeric, page)
    elif hook_style == "checklist":
        items = _checklist_items(article)
        head = f"{pr}【確認チェックリスト】{title}"
        rest = LIMIT - cert_weighted_length(head + page)
        width = rest // len(items) - cert_weighted_length("\n・")
        hook = head + "".join(f"\n・{_condense_text(item, width)}" for item in items) + page
    elif article.lead:
        hook = _fit(f"{pr}【要点】{title}\n", article.lead, page)
    else:
        hook = f"{pr}【要点】{title}{page}"
    posts = [hook]
    for number, takeaway in enumerate(takeaways, 1):
        head = f"{pr}要点{number}/{len(takeaways)}（{number + 1}/{total}）\n"
        closing = f"\n{HASHTAGS}" if cta_slot == "none" and number == len(takeaways) else ""
        posts.append(_fit(head, takeaway, closing))
    posts = [defang_bare_domains(post) for post in posts]
    scope = "（全文無料）" if article.is_free else "（一部有料）"
    cta = f"{pr}記事はnoteで公開しています{scope}（{total}/{total}）\n"
    if cta_slot == "reply":
        posts.append(f"{cta}{note_url or NOTE_URL_PLACEHOLDER}\n{HASHTAGS}")
    elif cta_slot == "profile":
        posts.append(f"{cta}プロフィールのリンクからどうぞ。\n{HASHTAGS}")
    if any(has_auto_link(post) for post in (posts[:-1] if cta_slot == "reply" else posts)):
        raise ValueError("リンクを置けない投稿に自動リンクが残っています")
    return posts


# --- 下書きの作成 ------------------------------------------------------------


def _channel_key(draft: Draft) -> object:
    return meta_of(draft).get("channel", "x")


def create_note_draft(
    article: ParsedNoteArticle,
    day: date,
    queue_dir: Path,
    config: Config,
    hook_style: str = "problem",
    cta_slot: str = "reply",
    channel: str = "x",
    note_url: str | None = None,
) -> Draft:
    """1記事分の下書きを作り、承認時と同じ検査まで済ませて返す。"""
    for name, value, allowed in (
        ("hook_style", hook_style, HOOK_STYLES),
        ("cta_slot", cta_slot, CTA_SLOTS),
        ("channel", channel, NOTE_CHANNELS),
    ):
        if value not in allowed:
            raise ValueError(f"{name} は {' / '.join(allowed)} で指定してください")
    if note_url is not None:
        if cta_slot != "reply":
            raise ValueError("--note-url は --cta-slot reply のときだけ指定できます")
        check_url(note_url, "note-url")
    posts = build_posts(article, hook_style, cta_slot, note_url, config.sponsored)
    source_key = f"{article.slug}:{hook_style}:{cta_slot}:{channel}"
    meta: Draft = {
        "source": "note-kapibara-ai",
        "note_slug": article.slug,
        "article_id": article.article_id,
        "title": article.title,
        "note_source_key": source_key,
        "hook_style": hook_style,
        "cta_slot": cta_slot,
        "channel": channel,
        "note_url": note_url,
        "is_free": article.is_free,
        "has_affiliate": article.has_affiliate,
        "sections": list(article.h2_highlights or article.h3_highlights),
    }
    draft = create_draft(NOTE_KIND, day.isoformat(), source_key, posts, meta)
    validate_content(draft)
    check_approval(NOTE_KIND, meta, posts, config.sponsored)
    for existing in list_drafts(queue_dir, kind=NOTE_KIND):
        # 同じ記事を X と Threads の両方で使えるよう、文面の重複は同じ投稿先の中だけで調べる。
        if meta_of(existing).get("note_source_key") == source_key or (
            _channel_key(existing) == channel and posts_of(existing) == posts
        ):
            raise ValueError(f"同じ内容の下書きが既に存在します: {existing.get('id')}")
    return draft


def make_draft(
    article: str,
    source: Path | None,
    day: date,
    queue_dir: Path,
    config: Config,
    hook_style: str = "problem",
    cta_slot: str = "reply",
    channel: str = "x",
    note_url: str | None = None,
) -> Draft:
    """指定した1記事から下書きを作る。有料記事は、公開部分だけを使って作る。"""
    parsed = load_article(resolve_article_path(article, source))
    return create_note_draft(
        parsed, day, queue_dir, config, hook_style, cta_slot, channel, note_url
    )


def make_daily(
    source: Path,
    day: date,
    queue_dir: Path,
    config: Config,
    hook_style: str = "auto",
    cta_slot: str = "reply",
    channel: str = "x",
) -> Draft:
    """この投稿先でまだ使っていない無料記事のうち、スラッグが最も小さいものから作る。"""
    used = {
        meta_of(draft).get("note_slug")
        for draft in list_drafts(queue_dir, kind=NOTE_KIND)
        if _channel_key(draft) == channel
    }
    for path in discover_articles(source):
        if path.parent.name in used:
            continue
        try:
            article = load_article(path)
        except ValueError as error:
            # 無料と確認できない記事は候補にしない。書きかけの1本で日次作成を止めない。
            print(f"警告: 記事を除外しました: {error}", file=sys.stderr)
            continue
        if not article.is_free:
            continue
        style = hook_style
        if hook_style == "auto":
            start = day.toordinal() % len(HOOK_STYLES)
            rotation = [*HOOK_STYLES[start:], *HOOK_STYLES[:start]]
            style = next(name for name in rotation if hook_error(article, name) is None)
        try:
            return create_note_draft(article, day, queue_dir, config, style, cta_slot, channel)
        except ValueError as error:
            raise ValueError(f"{article.slug}: {error}") from None
    raise ValueError(f"{channel} で未使用の無料記事がありません")
