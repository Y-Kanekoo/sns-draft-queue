"""取り込み時と承認時に共通で使う、禁止表現と広告表記の検査。"""

from __future__ import annotations

import re
import unicodedata

from .xtext import has_auto_link

HUB_KIND = "ai-hub"
RADAR_KIND = "ai-radar"
NOTE_KIND = "note"
# 外部の文面を元にするため、承認時にも禁止表現を調べる種別。
CHECKED_KINDS = {HUB_KIND, RADAR_KIND, NOTE_KIND}
NOTE_CHANNELS = ("x", "threads")
CTA_SLOTS = ("reply", "profile", "none")

# 文字の間に挟まれた空白・記号・長音は、表現の分断とみなして読み飛ばす。
GAP = r"[\W_ー]*"


def _spaced(*phrases: str) -> str:
    return "|".join(GAP.join(phrase) for phrase in phrases)


# 体験の捏造と誇大表現。キーは却下理由に表示する代表形。
PROHIBITED_PATTERNS = {
    # 「使ってみたい・みたく・みたかった」は願望であり、体験の主張ではないので除く。
    # 除外条件は直前の選択肢「使ってみた」だけに掛かる。記号を挟む場合は除外しない。
    "使ってみた": re.compile(
        _spaced("使ってみました", "使ってみた") + r"(?!い|く(?!らい)|かった)",
    ),
    "買ってよかった": re.compile(_spaced("買ってよかった", "買って良かった")),
    "実際に毎日使っています": re.compile(
        _spaced(
            *(
                f"実際に毎日使って{ending}"
                for ending in ("います", "ます", "いました", "ました", "いる", "る")
            )
        )
    ),
    "絶対稼げる": re.compile(
        _spaced("絶対稼げる", "絶対に稼げる", "絶対稼げます", "絶対に稼げます")
    ),
    "完全放置で": re.compile(_spaced("完全放置で")),
}
PROHIBITED_PHRASES = tuple(PROHIBITED_PATTERNS)

DISCLOSURE_RE = re.compile(
    r"(?<!\w)#(?:PR|広告|プロモーション)(?!\w)"
    r"|[【\[](?:PR|広告|プロモーション)[】\]]"
    r"|^[ \t]*PR[ \t]*(?::|$)",
    re.IGNORECASE | re.MULTILINE,
)
ANY_CASE_URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)


def normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _visible_text(text: str) -> str:
    """表記ゆれを揃え、タグとして表示されない URL のフラグメントを除く。"""
    normalized = unicodedata.normalize("NFKC", normalize_newlines(text))
    return ANY_CASE_URL_RE.sub(" ", normalized)


def find_prohibited(text: str) -> list[str]:
    """空白・記号・全半角・ゼロ幅文字の違いを無視して禁止表現を探す。"""
    visible = "".join(
        char for char in unicodedata.normalize("NFKC", text) if unicodedata.category(char) != "Cf"
    )
    return [phrase for phrase, pattern in PROHIBITED_PATTERNS.items() if pattern.search(visible)]


def has_disclosure(text: str) -> bool:
    """URL のフラグメントを除いた本文に広告表記があるか調べる。"""
    return bool(DISCLOSURE_RE.search(_visible_text(text)))


def has_hashtag(text: str, tag: str) -> bool:
    """本文にタグがあるか、広告表記の検査と同じ境界条件で調べる。"""
    name = re.escape(unicodedata.normalize("NFKC", tag))
    return bool(re.search(rf"(?<!\w){name}(?!\w)", _visible_text(text), re.IGNORECASE))


def check_sponsored(value: object) -> None:
    """文字列の "false" などが真として扱われるのを防ぐ。"""
    if not isinstance(value, bool):
        raise ValueError("sponsored は true / false で指定してください")


def note_link_reasons(meta: dict[str, object], posts: list[str]) -> list[str]:
    """note の投稿のうち、リンクを置けない投稿にある自動リンクを理由として返す。

    リンクを置けるのは、リプ欄 CTA（cta_slot が reply）で2件以上あるときの最終投稿だけ。
    """
    allows_last = meta.get("cta_slot") == "reply" and len(posts) >= 2
    return [
        f"{index}件目の投稿に自動リンクになる URL またはドメインが含まれます"
        for index, post in enumerate(posts[:-1] if allows_last else posts, 1)
        if has_auto_link(post)
    ]


def check_approval(
    kind: object, meta: dict[str, object], posts: list[str], sponsored: bool
) -> None:
    """編集後の文面が規約を満たすか、承認の直前に確かめる。"""
    checked = kind in CHECKED_KINDS
    reasons = (
        [f"禁止表現「{phrase}」を含みます" for phrase in find_prohibited("\n".join(posts))]
        if checked
        else []
    )
    if kind == NOTE_KIND:
        reasons.extend(note_link_reasons(meta, posts))
    # note は、広告なしと確認できた記録（false）がなければ広告を含むものとして扱う。
    unconfirmed = kind == NOTE_KIND and meta.get("has_affiliate") is not False
    if meta.get("is_pr") or meta.get("has_affiliate") or unconfirmed or (checked and sponsored):
        reasons.extend(
            f"{index}件目の投稿に #PR 等の広告表記がありません"
            for index, post in enumerate(posts, 1)
            if not has_disclosure(post)
        )
    if reasons:
        raise ValueError("承認できません: " + "、".join(reasons))
