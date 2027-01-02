"""Phase 3（note ティーザー・metrics analyze・X 文字数の境界）の回帰テスト（G1..G13 / S1..S8）。"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import cast

import pytest

from sns_draft_queue import metrics, note, publish, qa, queue, xtext
from sns_draft_queue.cert import make_daily as make_cert_daily
from sns_draft_queue.cli import _list_label, _resolve_queue_dir, main, parser
from sns_draft_queue.compliance import check_approval, has_disclosure
from sns_draft_queue.config import Config
from sns_draft_queue.xtext import (
    LIMIT,
    cert_weighted_length,
    defang_bare_domains,
    has_auto_link,
    threads_length,
    weighted_length,
)

REPO_ROOT = Path(__file__).parents[1]
DAY = date(2027, 1, 2)
NOTE_URL = "https://note.com/example/n/n016example"
BOUNDARY = "――ここから有料エリア（980円）――"
DENIAL = "【広告表記】この記事には、2027年1月時点でアフィリエイト広告や企業からの依頼（PR）は含まれていません。"
CONCLUSION = """**先に結論**

- 付属クレジットは月100ドルです
- 使わない分は翌月に繰り越せません
- 契約前に公式ページで条件を確認します
"""
OLD_HEADER = "date,plan,post_id,impressions,app_uu,followers,bookmarks,note"


def _article(
    body: str = CONCLUSION,
    *,
    price: str = "無料（0円、全文公開）",
    title: str = "定額プランの比較",
    disclosure: str = DENIAL,
    lead: str = "この記事では料金の違いを整理します。",
) -> str:
    return (
        f"# {title}\n\n- 記事ID：016\n- ステータス：内部メモ（未投稿）\n- 価格：{price}\n"
        f"- 元原稿：original.md\n\n---\n\n{disclosure}\n\n"
        f"カピバラのAI便りです。話題を紹介します。\n\n{lead}\n\n{body}"
    )


def _write(root: Path, slug: str, text: str) -> Path:
    path = root / "articles" / slug / "revised.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make(root: Path, slug: str = "016-plans", **options: str) -> queue.Draft:
    return note.make_draft(slug, root, DAY, root / "queue", Config(), **options)


def _posts(draft: queue.Draft) -> list[str]:
    return cast(list[str], draft["posts"])


def _meta(draft: queue.Draft) -> queue.Draft:
    return cast(queue.Draft, draft["meta"])


def _run(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["sns-queue", *args])
    return main()


def _note_draft(
    posts: list[str],
    *,
    channel: object = "x",
    cta_slot: object = "reply",
    has_affiliate: object = False,
    **extra: object,
) -> queue.Draft:
    """記事を介さずに、検査対象の下書きを直接作る。"""
    meta: queue.Draft = {"channel": channel, "cta_slot": cta_slot, "has_affiliate": has_affiliate}
    draft = queue.create_draft("note", "2027-01-02", "direct", posts, meta)
    draft.update(extra)
    return draft


# --- G1 / S2: 有料部分のゼロ漏洩と無料記事の厳密な判定 ------------------------


PAID_BODY = f"""**先に結論**

- 公開の要点その1です

### 1. 公開の見出し

- 公開の箇条書きです

公開の段落です。

{BOUNDARY}

## まとめ

- 秘密の結論です
- 秘密の数値は500円です

## 秘密のH2

### 秘密のH3

秘密の段落です。

---

秘密の後書きです。
"""


@pytest.mark.parametrize("hook_style", note.HOOK_STYLES)
@pytest.mark.parametrize("cta_slot", ["reply", "profile", "none"])
def test_g1_paid_text_never_reaches_posts_or_meta(
    tmp_path: Path, hook_style: str, cta_slot: str
) -> None:
    _write(tmp_path, "016-plans", _article(PAID_BODY, price="980円（4章以降が有料エリア）"))
    if hook_style == "number":
        # 数値は有料側にしかないため、フックの候補としても使われない。
        with pytest.raises(ValueError, match="数値を含む要点がない"):
            _make(tmp_path, hook_style=hook_style, cta_slot=cta_slot)
        return
    draft = _make(tmp_path, hook_style=hook_style, cta_slot=cta_slot)
    blob = json.dumps(draft, ensure_ascii=False)
    assert "秘密" not in blob
    assert "内部メモ" not in blob and "original.md" not in blob
    assert str(tmp_path) not in blob
    assert _meta(draft)["sections"] == ["公開の見出し"]
    assert _meta(draft)["is_free"] is False
    if cta_slot != "none":
        assert "（一部有料）" in _posts(draft)[-1]


@pytest.mark.parametrize(
    "boundary",
    [
        BOUNDARY,
        "ーーーここから先は有料です",
        "**――ここから有料エリア――**",
        "\u200b――ここから有料エリア――",
        "===ここから先は有料===",
    ],
)
def test_g1_earliest_boundary_candidate_wins(boundary: str) -> None:
    body = f"{CONCLUSION}\n{boundary}\n\n## まとめ\n\n- 秘密\n\n{BOUNDARY}\n\n- 秘密2\n"
    parsed = note.parse_article(_article(body, price="980円"), "016-plans")
    assert "秘密" not in repr(parsed)


def test_g1_boundary_hidden_by_unicode_line_separator_is_still_found() -> None:
    body = f"{CONCLUSION}\n公開の文\u2028{BOUNDARY}\u2028- 秘密\n\n{BOUNDARY}\n"
    assert "秘密" not in repr(note.parse_article(_article(body, price="980円"), "016-plans"))


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (_article(price="980円"), "境界線が見つかりません"),
        (
            _article(f"{CONCLUSION}\n```\n{BOUNDARY}\n```\n", price="980円"),
            "境界線が見つかりません",
        ),
        # 装飾の違う境界線だけでは、どこからが有料か確定できない。
        (_article(f"{CONCLUSION}\nーーここから有料\n", price="980円"), "境界線が見つかりません"),
        (_article().replace("- 価格：無料（0円、全文公開）\n", ""), "価格がありません"),
        (_article().replace("- 元原稿", "- 想定価格：980円\n- 元原稿"), "価格が複数"),
        (_article().replace("# 定額プランの比較", ""), "題名"),
        (_article().replace("\n---\n", "\n"), "--- がありません"),
        (_article(f"{CONCLUSION}\n{BOUNDARY}\n"), "無料の記事に有料エリア"),
        (_article(f"{CONCLUSION}\nここから先は有料です\n"), "無料の記事に有料エリア"),
        # 区切り線のない有料記事で、後書きの --- をヘッダの終わりと誤認しない。
        (
            _article(f"{CONCLUSION}\n{BOUNDARY}\n\n---\n\n- 秘密\n").replace("\n---\n", "\n", 1),
            "--- がありません",
        ),
    ],
)
def test_g1_ambiguous_articles_are_rejected(text: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        note.parse_article(text, "016-plans")


@pytest.mark.parametrize(
    "price",
    ["無料", "無料（0円）", "無料(0円)", "無料（０円、全文公開）", "無料（0円、全文無料）"],
)
def test_s2_exact_free_prices(price: str) -> None:
    assert note.parse_article(_article(price=price), "016-plans").is_free is True


@pytest.mark.parametrize(
    "price",
    [
        "一部無料",
        "無料公開中（途中から¥980）",
        "無料→９８０円",
        "無料（0円、途中から980円）",
        "無料（0円、一部有料）",
        "無料（期間限定）",
        "無料 980円",
        "初月無料",
        "0円",
        "非無料",
        "未定",
        "",
    ],
)
def test_s2_other_prices_are_never_free(price: str) -> None:
    with pytest.raises(ValueError, match="有料記事に有料エリアの境界線が見つかりません"):
        note.parse_article(_article(price=price), "016-plans")
    body = f"{CONCLUSION}\n{BOUNDARY}\n"
    assert note.parse_article(_article(body, price=price), "016-plans").is_free is False


# --- G2 / G11: 記事以外の入力・コメント・フェンス・パス・サイズ ----------------


@pytest.mark.parametrize("prefix", ["---\n", "\n\n---\n", "\ufeff---\n", "<!-- x -->\n---\n"])
def test_g2_frontmatter_is_rejected(tmp_path: Path, prefix: str) -> None:
    _write(tmp_path, "016-plans", f"{prefix}draft: secret\n---\n{_article()}")
    with pytest.raises(ValueError, match="frontmatter"):
        _make(tmp_path)


def test_g2_comments_and_fences_are_removed() -> None:
    body = (
        "**先に結論**\n\n- 公開1<!-- 秘密A -->です\n<!-- 秘密B\n- 秘密C\n-->\n- 公開2\n\n"
        "~~~\n- 秘密D\n```\n- 秘密E\n~~~\n\n````\n```\n- 秘密F\n````\n\n- 公開3\n\n"
        "```python\n- 秘密G\n"
    )
    parsed = note.parse_article(_article(body), "016-plans")
    assert parsed.takeaways == ("公開1です", "公開2", "公開3")
    assert "秘密" not in repr(parsed)
    with pytest.raises(ValueError, match="コメントが閉じられていません"):
        note.parse_article(_article(f"{CONCLUSION}\n<!-- 閉じ忘れ\n"), "016-plans")


@pytest.mark.parametrize("name", ["review_notes.md", "original.md", "en_reader_note.md", "a.txt"])
def test_g2_only_revised_md_can_be_named_directly(tmp_path: Path, name: str) -> None:
    other = _write(tmp_path, "016-plans", _article()).with_name(name)
    other.write_text(_article(), encoding="utf-8")
    with pytest.raises(ValueError, match=r"revised\.md"):
        _make(tmp_path, str(other))


def test_g11_article_can_be_found_by_path_directory_slug_or_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path, "016-plans", _article())
    for article in (str(path), str(path.parent), "016-plans", "016"):
        assert note.resolve_article_path(article, tmp_path) == path
    assert note.resolve_article_path("016", tmp_path / "articles") == path
    assert note.resolve_article_path(str(path)) == path
    monkeypatch.chdir(path.parent)
    assert note.resolve_article_path("revised.md").samefile(path)
    assert note.resolve_article_path(".").samefile(path)


@pytest.mark.parametrize(
    "article",
    ["", "016\n", "016\x00", "..", "../016-plans", "016-plans/../../x", "-x", "999", "０１６"],
)
def test_g11_invalid_article_names_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, article: str
) -> None:
    _write(tmp_path, "016-plans", _article())
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError):
        note.resolve_article_path(article, tmp_path)


def test_g11_traversal_symlink_and_ambiguity_are_rejected(tmp_path: Path) -> None:
    outside = _write(tmp_path / "outside", "020-other", _article())
    root = tmp_path / "root"
    _write(root, "016-plans", _article())
    _write(root, "016-prices", _article())
    with pytest.raises(ValueError, match="1つに決められません"):
        note.resolve_article_path("016", root)
    with pytest.raises(ValueError, match="外にあります"):
        note.resolve_article_path(str(outside), root)
    with pytest.raises(ValueError, match="--source"):
        note.resolve_article_path("016-plans")
    (root / "articles/021-dir").symlink_to(outside.parent, target_is_directory=True)
    (root / "articles/022-file").mkdir()
    (root / "articles/022-file/revised.md").symlink_to(outside)
    for article in ("021-dir", "022-file", str(root / "articles/021-dir")):
        with pytest.raises(ValueError, match="シンボリックリンク"):
            note.resolve_article_path(article, root)
    assert [path.parent.name for path in note.discover_articles(root)] == [
        "016-plans",
        "016-prices",
    ]


def test_g11_size_limit_and_invalid_utf8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert note.MAX_ARTICLE_BYTES == 5 * 1024 * 1024
    path = _write(tmp_path, "016-plans", _article())
    size = path.stat().st_size
    monkeypatch.setattr(note, "MAX_ARTICLE_BYTES", size)
    assert note.read_article(path)
    monkeypatch.setattr(note, "MAX_ARTICLE_BYTES", size - 1)
    with pytest.raises(ValueError, match="上限"):
        note.read_article(path)
    path.write_bytes(b"\xff\xfe# x")
    with pytest.raises(ValueError, match="UTF-8 として読み取れません"):
        note.read_article(path)


@pytest.mark.parametrize(
    "line", ["[" * 200_000, "<!--x-->" * 50_000, "# " + " " * 200_000 + "x", "](" * 100_000]
)
def test_g11_parser_is_linear_on_hostile_lines(line: str) -> None:
    start = time.perf_counter()
    note.parse_article(_article(f"{CONCLUSION}\n{line}\n"), "016-plans")
    assert time.perf_counter() - start < 5.0


# --- S1: 広告表記の fail-closed 判定 ------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        DENIAL,
        "【広告表記】本記事にはアフィリエイトリンクは含まれていません。",
        "【広告表記】なし",
        "【PR】ありません",
        "【広告】なし。",
        "> **【広告表記】** 本記事に広告・PRは含みません。",
    ],
)
def test_s1_explicit_denials(line: str) -> None:
    assert note.parse_article(_article(disclosure=line), "016-plans").has_affiliate is False


@pytest.mark.parametrize(
    "line",
    [
        "【広告表記】アフィリエイトリンクを含みます。購入者の追加負担はありません",
        "【広告表記】広告を含みます（追加費用なし）",
        "【広告表記】本記事にはアフィリエイトリンクは含まれていません。ただし一部は広告です。",
        "【広告表記】本記事にはアフィリエイトリンクは含まれていません。\n一部のリンクは広告です。",
        "【広告表記】",
        "【広告表記】\n\nなし",
        "【PR】株式会社の提供です",
        "本記事の【広告表記】なし",
        "【広告表記】なし\n\n【PR】提供を受けています",
        "【広告表記】なし\n\n本記事はアフィリエイト広告を利用しています。",
        "【広告表記】なし\n\n#PR 提供記事",
        "```\n【広告表記】なし\n```",
        "<!-- 【広告表記】なし -->",
        "",
    ],
)
def test_s1_anything_else_is_treated_as_affiliate(tmp_path: Path, line: str) -> None:
    _write(tmp_path, "016-plans", _article(disclosure=line))
    draft = _make(tmp_path)
    assert _meta(draft)["has_affiliate"] is True
    assert all(post.startswith("PR\n") for post in _posts(draft))
    assert all(has_disclosure(post) for post in _posts(draft))


def test_s1_disclosure_below_the_paywall_counts_but_does_not_leak(tmp_path: Path) -> None:
    for slug, line, expected in (
        ("016-ad", "【広告表記】秘密の提携先のアフィリエイトリンクを含みます。", True),
        ("017-none", "【広告表記】なし", False),
    ):
        body = f"{CONCLUSION}\n{BOUNDARY}\n\n{line}\n"
        _write(tmp_path, slug, _article(body, price="980円", disclosure=""))
        draft = _make(tmp_path, slug)
        assert _meta(draft)["has_affiliate"] is expected
        assert "秘密" not in json.dumps(draft, ensure_ascii=False)
    # 無料側の否定より、有料側の広告表記を優先する。
    body = f"{CONCLUSION}\n{BOUNDARY}\n\n【広告表記】広告を含みます\n"
    assert note.parse_article(_article(body, price="980円"), "016-plans").has_affiliate is True


@pytest.mark.parametrize("flag", [True, None, "false", 0])
def test_s1_approval_requires_disclosure_unless_confirmed_false(
    tmp_path: Path, flag: object
) -> None:
    draft = _note_draft(["本文", "案内"], has_affiliate=flag)
    queue.save_new(tmp_path, draft)
    with pytest.raises(ValueError, match="広告表記がありません"):
        queue.transition(tmp_path, str(draft["id"]), "approved")
    meta = {key: value for key, value in _meta(draft).items() if key != "has_affiliate"}
    with pytest.raises(ValueError, match="1件目の投稿に #PR"):
        check_approval("note", meta, ["本文", "案内"], False)
    check_approval("note", meta, ["PR\n本文", "PR\n案内"], False)


def test_s1_sponsored_config_adds_disclosure(tmp_path: Path) -> None:
    _write(tmp_path, "016-plans", _article())
    config = Config(sponsored=True)
    draft = note.make_draft("016", tmp_path, DAY, tmp_path / "queue", config)
    assert all(post.startswith("PR\n") for post in _posts(draft))


# --- S6: 要点の補充と上限 -----------------------------------------------------


def _bullets(prefix: str, count: int) -> str:
    return "\n".join(f"- {prefix}{number}です" for number in range(1, count + 1))


@pytest.mark.parametrize(
    ("conclusions", "expected"),
    [
        (0, ["本文1です", "本文2です", "本文3です", "本文4です", "本文5です", "本文6です"]),
        (1, ["結論1です", "本文1です", "本文2です", "本文3です", "本文4です", "本文5です"]),
        (2, ["結論1です", "結論2です", "本文1です", "本文2です", "本文3です", "本文4です"]),
        (3, ["結論1です", "結論2です", "結論3です"]),
        (8, [f"結論{number}です" for number in range(1, 7)]),
    ],
)
def test_s6_takeaways_are_replenished_in_order_up_to_the_cap(
    conclusions: int, expected: list[str]
) -> None:
    body = (
        f"## 最初の節\n\n{_bullets('本文', 8)}\n\n## まとめ\n\n{_bullets('結論', conclusions)}\n\n"
        "## 出典\n\n- 使わない出典\n\n**公式**\n\n- 使わない小見出しの出典\n\n"
        "## 確認した範囲\n\n- 使わない範囲\n"
    )
    parsed = note.parse_article(_article(body), "016-plans")
    assert list(parsed.takeaways) == expected
    assert len(parsed.takeaways) <= note.TAKEAWAY_CAP == 6


def test_s6_paragraphs_are_the_last_resort_and_duplicates_are_dropped() -> None:
    body = (
        "## まとめ\n\n- 結論です\n\n## 節\n\n- 結論です\n- 補足です\n\n段落1です。\n\n段落2です。\n"
    )
    parsed = note.parse_article(_article(body), "016-plans")
    assert parsed.takeaways == ("結論です", "補足です", "段落1です。", "段落2です。")
    with pytest.raises(ValueError, match="要点を取り出せません"):
        note.parse_article(_article("## 出典\n\n- 出典だけ\n"), "016-plans")


def test_s6_nested_numbered_and_table_lines_are_not_takeaways() -> None:
    body = (
        "**先に結論**\n\n- 親1です\n  続きです\n    - 子です\n- 親2です\n- [x] 親3です\n"
        "\n1. 手順です\n\n| 表 | 値 |\n|---|---|\n\n> 引用です\n"
    )
    assert note.parse_article(_article(body), "016-plans").takeaways == (
        "親1です続きです",
        "親2です",
        "親3です",
    )


# --- フック・CTA・文面 --------------------------------------------------------


def test_hooks_cta_and_numbering(tmp_path: Path) -> None:
    body = (
        f"{CONCLUSION}- 4件目は80%です\n\n## 何が起きたか\n\n## 固有の見出し\n\n### 手順1：登録\n"
    )
    _write(tmp_path, "016-plans", _article(body, title="【2027年版】料金の比較"))
    problem = _make(tmp_path, note_url=NOTE_URL)
    posts = _posts(problem)
    assert posts[0] == (
        "【要点】2027年版・料金の比較\nこの記事では料金の違いを整理します。\n（1/5）"
    )
    assert posts[1] == "要点1/3（2/5）\n付属クレジットは月100ドルです"
    assert posts[4] == (
        f"記事はnoteで公開しています（全文無料）（5/5）\n{NOTE_URL}\n{note.HASHTAGS}"
    )
    assert _meta(problem) == {
        "source": "note-kapibara-ai",
        "note_slug": "016-plans",
        "article_id": "016",
        "title": "2027年版・料金の比較",
        "note_source_key": "016-plans:problem:reply:x",
        "hook_style": "problem",
        "cta_slot": "reply",
        "channel": "x",
        "note_url": NOTE_URL,
        "is_free": True,
        "has_affiliate": False,
        "sections": ["何が起きたか", "固有の見出し"],
    }
    # 数値は、本文の投稿に使わない4件目以降を優先し、同じ要点を繰り返さない。
    number = _posts(_make(tmp_path, hook_style="number", cta_slot="none"))
    assert "【数字で確認】" in number[0] and "4件目は80%です" in number[0]
    assert len(number) == 4 and not any("4件目" in post for post in number[1:])
    assert number[-1].endswith(f"\n{note.HASHTAGS}")
    checklist = _posts(_make(tmp_path, hook_style="checklist", cta_slot="profile"))
    assert checklist[0].splitlines()[1:4] == ["・固有の見出し", "・手順1：登録", "・何が起きたか"]
    assert "プロフィール" in checklist[-1] and not has_auto_link(checklist[-1])


def test_number_hook_reuses_body_takeaway_without_duplication(tmp_path: Path) -> None:
    _write(tmp_path, "016-plans", _article())
    posts = _posts(_make(tmp_path, hook_style="number"))
    assert "月100ドル" in posts[0]
    assert len(posts) == 4 and not any("月100ドル" in post for post in posts[1:])
    single = note.parse_article(_article("- 5件です\n"), "016-plans")
    assert note.hook_error(single, "number") == "要点が1件しかないため、number フックを作れません"


def test_note_url_requires_reply_and_valid_url(tmp_path: Path) -> None:
    _write(tmp_path, "016-plans", _article())
    with pytest.raises(ValueError, match="--cta-slot reply"):
        _make(tmp_path, cta_slot="profile", note_url=NOTE_URL)
    with pytest.raises(ValueError, match="note-url"):
        _make(tmp_path, note_url="javascript:alert(1)")
    for name in ("hook_style", "cta_slot", "channel"):
        with pytest.raises(ValueError, match=name):
            _make(tmp_path, **{name: "Unknown"})


def test_markdown_is_removed_from_posts(tmp_path: Path) -> None:
    body = (
        "**先に結論**\n\n- **太字**と*斜体*と`code_x`と[名前](https://example.org/a_(b))です\n"
        "- ![画像](https://example.org/i.png)<b>強調</b>の詳細（https://example.org/）\n"
        "- 参照[資料][ref]と注[^1]と<https://example.org>\u202eです\n"
    )
    _write(tmp_path, "016-plans", _article(body))
    assert note.load_article(tmp_path / "articles/016-plans/revised.md").takeaways == (
        "太字と斜体とcode_xと名前です",
        "強調の詳細",
        "参照資料と注とです",
    )


@pytest.mark.parametrize("budget", [20, 41, 80, 200])
def test_condense_marks_every_omission(budget: int) -> None:
    text = "最初の文（補足。括弧の中）です。ただし、条件があります。" + "長い文が、続きます" * 30
    shortened = note._condense_text(text, budget)
    assert cert_weighted_length(shortened) <= budget
    assert "…" in shortened[-3:]
    assert shortened.count("（") == shortened.count("）")
    assert note._condense_text("短い文。", budget) == "短い文。"


def test_condense_defangs_domains_created_by_the_cut() -> None:
    # 「a.comb」はドメインではないが、途中で切ると「a.com」が現れる。
    text = "あ" * 10 + " example.comb" + "z" * 300
    for budget in range(30, 60):
        shortened = note._condense_text(text, budget)
        assert not has_auto_link(shortened)
        assert cert_weighted_length(shortened) <= budget


# --- G3 / G4: 日次選定とチャネル別の重複排除 ----------------------------------


def _daily_source(root: Path) -> None:
    _write(root, "001-paid", _article(PAID_BODY, price="980円"))
    _write(root, "002-partly", _article(price="一部無料"))
    _write(root, "016-first", _article())
    _write(root, "017-second", _article(CONCLUSION.replace("100ドル", "低額"), title="別の記事"))
    (root / "articles/003-no-revised").mkdir()


def test_g3_g4_daily_uses_free_articles_once_per_channel(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _daily_source(tmp_path)
    qdir = tmp_path / "queue"
    for channel in ("x", "threads"):
        picked = []
        for offset in range(2):
            draft = note.make_daily(
                tmp_path, DAY + timedelta(days=offset), qdir, Config(), channel=channel
            )
            queue.save_new(qdir, draft)
            picked.append(_meta(draft)["note_slug"])
        assert picked == ["016-first", "017-second"]
        with pytest.raises(ValueError, match=f"{channel} で未使用の無料記事がありません"):
            note.make_daily(tmp_path, DAY, qdir, Config(), channel=channel)
    assert "警告: 記事を除外しました: 記事を読み取れません: 002-partly" in capsys.readouterr().err


def test_g4_same_article_is_allowed_across_channels_but_not_within(tmp_path: Path) -> None:
    _write(tmp_path, "016-plans", _article())
    qdir = tmp_path / "queue"
    first = _make(tmp_path, channel="x")
    queue.save_new(qdir, first)
    threads = _make(tmp_path, channel="threads")
    queue.save_new(qdir, threads)
    assert _posts(first) == _posts(threads)
    for channel in ("x", "threads"):
        with pytest.raises(ValueError, match="既に存在します"):
            _make(tmp_path, channel=channel)
    # 記録のキーが違っても、同じ投稿先で同じ文面なら拒否する。却下済みも対象。
    queue.transition(qdir, str(first["id"]), "rejected", "見送り")
    stored = queue.load(qdir, str(first["id"]))
    _meta(stored)["note_source_key"] = "other"
    queue.save(qdir, stored)
    with pytest.raises(ValueError, match="既に存在します"):
        _make(tmp_path, channel="x")


def test_daily_auto_hook_rotates_and_skips_missing_numbers(tmp_path: Path) -> None:
    _write(tmp_path, "016-plans", _article(f"{CONCLUSION}\n## 固有の見出し\n"))
    _write(
        tmp_path / "plain",
        "016-plans",
        _article("## まとめ\n\n- 要点だけです\n\n## 固有の見出し\n\n- 補足です\n"),
    )
    styles = []
    for offset in range(3):
        day = DAY + timedelta(days=offset)
        for root in (tmp_path, tmp_path / "plain"):
            draft = note.make_daily(root, day, tmp_path / "none", Config())
            styles.append((day.toordinal() % 3, root.name, _meta(draft)["hook_style"]))
    actual = {(index, name == "plain"): style for index, name, style in styles}
    assert actual == {
        (0, False): "problem",
        (0, True): "problem",
        (1, False): "number",
        (1, True): "checklist",
        (2, False): "checklist",
        (2, True): "checklist",
    }
    with pytest.raises(ValueError, match="016-plans: 数値を含む要点"):
        note.make_daily(tmp_path / "plain", DAY, tmp_path / "none", Config(), "number")


# --- G7 / S3 / S4: 自動リンク -------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "x.com/x.coma?q=1é.de",
        "Z.ai と skill.md と note.com",
        "x.com/?q=1é.de/?q=1é.de/?q=1é.de",
        "合計-t.ID、です.x.com(,、ü.de",
        "sub.example.co.jp/path?x=a.b",
        "x.id.foo.com.zzz",
    ],
)
def test_s3_defang_reaches_a_fixpoint(value: str) -> None:
    assert has_auto_link(value)
    defanged = defang_bare_domains(value)
    assert has_auto_link(defanged) is False
    assert defang_bare_domains(defanged) == defanged
    assert defanged.replace("．", ".") == value


def test_s3_defang_is_safe_even_when_passes_run_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xtext, "MAX_DEFANG_PASSES", 1)
    assert has_auto_link(defang_bare_domains("x.com/x.coma?q=1é.de")) is False
    assert defang_bare_domains("料金は3.5ドル、Node.js 22.1") == "料金は3.5ドル、Node.js 22.1"


def test_g7_generated_posts_have_no_auto_links_outside_cta(tmp_path: Path) -> None:
    body = CONCLUSION.replace("付属クレジット", "Z.ai と skill.md").replace("使わない", "ü.de の")
    _write(tmp_path, "016-plans", _article(body, title="note.com の使い方", lead="x.com です。"))
    for slot in ("reply", "profile", "none"):
        posts = _posts(_make(tmp_path, cta_slot=slot))
        assert not any(has_auto_link(post) for post in (posts[:-1] if slot == "reply" else posts))
    assert "Z．ai と skill．md" in posts[1]


@pytest.mark.parametrize("injected", ["https://example.org/a", "HTTPS://EXAMPLE.ORG", "skill.md"])
def test_g7_links_added_later_are_rejected_by_approve_and_publish(
    tmp_path: Path, injected: str
) -> None:
    qdir = tmp_path / "queue"
    _write(tmp_path, "016-plans", _article())
    draft = _make(tmp_path, note_url=NOTE_URL)
    draft_id = str(draft["id"])
    _posts(draft)[0] += f" {injected}"
    queue.save_new(qdir, draft)
    with pytest.raises(ValueError, match="1件目の投稿に自動リンク"):
        queue.transition(qdir, draft_id, "approved")
    # 承認記録のハッシュまで作り直されても、publish の再検査で止める。
    draft["status"] = "approved"
    cast(list[queue.Draft], draft["history"]).append(
        {
            "at": queue.now(),
            "action": "approved",
            "note": "",
            "content_sha256": queue.approval_digest(draft),
        }
    )
    with pytest.raises(ValueError, match="1件目の投稿に自動リンク"):
        publish.publish(draft, tmp_path / "outbox")
    assert not (tmp_path / "outbox").exists()
    with pytest.raises(ValueError, match="1件目の投稿に自動リンク"):
        check_approval("note", _meta(draft), _posts(draft), False)


@pytest.mark.parametrize(
    ("posts", "cta_slot", "allowed"),
    [
        (["本文", f"案内 {NOTE_URL}"], "reply", True),
        ([f"本文 {NOTE_URL}"], "reply", False),
        (["本文", f"案内 {NOTE_URL}"], "profile", False),
        (["本文", f"案内 {NOTE_URL}"], "none", False),
        ([f"本文 {NOTE_URL}", "案内"], "reply", False),
    ],
)
def test_s4_url_is_allowed_only_in_the_last_post_of_a_reply_thread(
    posts: list[str], cta_slot: str, allowed: bool
) -> None:
    draft = _note_draft(posts, cta_slot=cta_slot)
    if allowed:
        queue.validate_content(draft)
        check_approval("note", _meta(draft), posts, False)
        return
    with pytest.raises(ValueError, match="自動リンク"):
        queue.validate_content(draft)
    with pytest.raises(ValueError, match="自動リンク"):
        check_approval("note", _meta(draft), posts, False)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("channel", "Threads"),
        ("channel", "threads "),
        ("channel", "twitter"),
        ("channel", None),
        ("channel", ["x"]),
        ("cta_slot", "Reply"),
        ("cta_slot", ""),
        ("cta_slot", None),
        ("cta_slot", {"a": 1}),
    ],
)
def test_s4_import_rejects_unknown_enum_values(tmp_path: Path, name: str, value: object) -> None:
    draft = _note_draft(["本文", "案内"])
    _meta(draft)[name] = value
    source = tmp_path / "source"
    queue.save_new(source, draft)
    with pytest.raises(ValueError, match=f"取り込めない下書きです.*{name} は"):
        queue.import_drafts(tmp_path / "queue", source)
    assert not (tmp_path / "queue").exists()


@pytest.mark.parametrize("kind", ["Note", "NOTE", " note"])
def test_s4_misspelled_note_kind_cannot_skip_the_checks(tmp_path: Path, kind: str) -> None:
    draft = _note_draft([f"本文 {NOTE_URL}"], kind=kind)
    queue.save_new(tmp_path / "source", draft)
    with pytest.raises(ValueError, match="kind は note"):
        queue.import_drafts(tmp_path / "queue", tmp_path / "source")


def test_s4_answer_posts_cannot_shift_the_cta_position() -> None:
    draft = _note_draft(["本文", "案内"], answer_posts=["解答"])
    with pytest.raises(ValueError, match="answer_posts"):
        queue.validate_content(draft)


# --- G10 / S5: Threads --------------------------------------------------------


def _long_url_post(length: int) -> str:
    """X では23字に数えられる長い URL で、実際の文字数だけを伸ばす。"""
    return "https://example.org/" + "a" * (length - 20)


EMOJI_POST = "😀" * 130


@pytest.mark.parametrize("last", [_long_url_post(501), EMOJI_POST])
def test_s5_threads_limit_is_enforced_on_every_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, last: str
) -> None:
    assert weighted_length(last) <= LIMIT
    queue.validate_content(_note_draft(["本文", last], channel="x"))
    draft = _note_draft(["本文", last], channel="threads")
    draft_id = str(draft["id"])
    with pytest.raises(ValueError, match="2件目の投稿が Threads の500字"):
        queue.validate_content(draft)
    source = tmp_path / "source"
    queue.save_new(source, draft)
    with pytest.raises(ValueError, match="Threads の500字"):
        queue.read_import(source / f"{draft_id}.json")
    with pytest.raises(ValueError, match="Threads の500字"):
        queue.transition(source, draft_id, "approved")
    forged = queue.load(source, draft_id)
    forged["status"] = "approved"
    forged["history"] = [
        {
            "at": queue.now(),
            "action": "approved",
            "note": "",
            "content_sha256": queue.approval_digest(forged),
        }
    ]
    with pytest.raises(ValueError, match="Threads の500字"):
        queue.verify_approval(forged)
    # edit: 正常な下書きを、上限を超える内容に書き換えようとした場合。
    qdir = tmp_path / "queue"
    queue.save_new(qdir, _note_draft(["本文", "案内"], channel="threads"))
    before = (qdir / f"{draft_id}.json").read_bytes()
    editor = tmp_path / "editor.py"
    editor.write_text(
        "import json, sys\n"
        f"open(sys.argv[1], 'w', encoding='utf-8').write(json.dumps(['本文', {last!r}]))\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EDITOR", f"{sys.executable} {editor}")
    with pytest.raises(ValueError, match="Threads の500字"):
        queue.edit(qdir, draft_id)
    assert (qdir / f"{draft_id}.json").read_bytes() == before


def test_s5_generation_checks_threads_limit_and_boundary(tmp_path: Path) -> None:
    _write(tmp_path, "016-plans", _article())
    long_url = _long_url_post(600)
    assert _make(tmp_path, channel="x", note_url=long_url)
    with pytest.raises(ValueError, match="5件目の投稿が Threads の500字"):
        _make(tmp_path, channel="threads", note_url=long_url)
    queue.validate_content(_note_draft(["本文", _long_url_post(500)], channel="threads"))


def test_s5_threads_length_counts_emoji_in_utf8_bytes() -> None:
    assert threads_length("あA1。→") == 5
    assert threads_length("😀") == 4
    assert threads_length("✅") == 3
    assert threads_length("👨‍💻") == len("👨‍💻".encode())
    assert threads_length("❤️") == len("❤️".encode())
    for sample in ("あ", "😀a", "1\ufe0f\u20e3", "🇯🇵", NOTE_URL):
        assert threads_length(sample) >= len(sample)


def test_g10_threads_publish_and_mark_posted(tmp_path: Path) -> None:
    _write(tmp_path, "016-plans", _article())
    qdir = tmp_path / "queue"
    for channel, host in (("threads", "www.threads.com"), ("x", "x.com")):
        draft = _make(tmp_path, channel=channel, note_url=NOTE_URL)
        draft_id = str(draft["id"])
        queue.save_new(qdir, draft)
        approved = queue.transition(qdir, draft_id, "approved")
        markdown, html = publish.publish(approved, tmp_path / "outbox")
        for path in (markdown, html):
            text = path.read_text(encoding="utf-8")
            assert text.count(f"https://{host}/intent/post?text=") == 5
            assert "note 記事が公開済みか確認してから投稿してください。" in text
            assert "（最終投稿がリプ欄CTAです）" in text
        wrong, right = (
            ("https://x.com/a/status/1", "https://www.threads.com/@a.b_c/post/DAbc-1_2")
            if channel == "threads"
            else ("https://www.threads.com/@a/post/D1", "https://x.com/a/status/1")
        )
        with pytest.raises(ValueError, match="投稿URL"):
            queue.transition(qdir, draft_id, "posted", url=wrong)
        assert queue.transition(qdir, draft_id, "posted", url=right)["post_url"] == right


@pytest.mark.parametrize("cta_slot", ["profile", "none"])
def test_g10_publication_check_message_is_shown_for_every_cta(
    tmp_path: Path, cta_slot: str
) -> None:
    _write(tmp_path, "016-plans", _article())
    queue.save_new(tmp_path / "queue", _make(tmp_path, cta_slot=cta_slot))
    draft_id = next((tmp_path / "queue").glob("*.json")).stem
    approved = queue.transition(tmp_path / "queue", draft_id, "approved")
    text = publish.publish(approved, tmp_path / "outbox")[0].read_text(encoding="utf-8")
    assert "note 記事が公開済みか確認してから投稿してください。" in text
    assert "リプ欄CTA" not in text


@pytest.mark.parametrize(
    "url",
    [
        "http://www.threads.com/@a/post/D1",
        "https://threadsXcom/@a/post/D1",
        "https://threads.com.evil.example/@a/post/D1",
        "https://m.threads.com/@a/post/D1",
        "https://threads.com:443/@a/post/D1",
        "https://user:pw@" + "threads.com/@a/post/D1",
        "https://threads.com/@ａ/post/D1",
        "https://threads.com/a/post/D1",
        "https://threads.com/@a/post/",
        "https://threads.com/@a/post/D1/x",
        "https://threads.com/@a/post/D1\n",
        "https://threads.com/@" + "a" * 31 + "/post/D1",
    ],
)
def test_g10_invalid_threads_urls(url: str) -> None:
    with pytest.raises(ValueError, match="Threads の投稿URL"):
        queue.validate_threads_post_url(url)


@pytest.mark.parametrize("host", sorted(queue.THREADS_POST_URL_HOSTS))
def test_g10_valid_threads_urls_do_not_change_x_validation(host: str) -> None:
    url = f"https://{host}/@user.name_1/post/DAbc-1_2/"
    assert queue.validate_threads_post_url(url) == url
    with pytest.raises(ValueError, match="X の投稿URL"):
        queue.validate_post_url(url)
    assert publish.intent_url("a b") == "https://x.com/intent/post?text=a%20b"


def test_note_url_placeholder_blocks_approval(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, "016-plans", _article())
    draft = _make(tmp_path)
    assert queue.NOTE_URL_PLACEHOLDER in _posts(draft)[-1]
    assert queue.has_placeholder(draft)
    queue.save_new(tmp_path / "queue", draft)
    with pytest.raises(ValueError, match="^プレースホルダが残っています"):
        queue.transition(tmp_path / "queue", str(draft["id"]), "approved")
    assert "警告" not in capsys.readouterr().err


def test_prohibited_phrases_stop_generation_and_approval(tmp_path: Path) -> None:
    _write(tmp_path, "016-plans", _article(CONCLUSION.replace("確認します", "使ってみました")))
    with pytest.raises(ValueError, match="禁止表現"):
        _make(tmp_path)
    with pytest.raises(ValueError, match="禁止表現"):
        check_approval("note", {"has_affiliate": False}, ["使ってみた"], False)


# --- G5 / S8: analyze の集計と順位 --------------------------------------------


def _csv(path: Path, rows: list[dict[str, object]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=metrics.FIELDS, restval="")
        writer.writeheader()
        for row in rows:
            writer.writerow({"date": "2027-01-02", "plan": "N", "impressions": 100, **row})
    return path


def _keys(buckets: list[metrics.Bucket]) -> list[str]:
    return [bucket["key"] for bucket in buckets]


def test_g5_one_recorded_conversion_is_never_ranked(tmp_path: Path) -> None:
    rows: list[dict[str, object]] = [
        {"hook_style": "number", "link_clicks": 100, "conversions": 50},
        {"hook_style": "number"},
        {"hook_style": "number"},
        *({"hook_style": "problem", "link_clicks": 10, "conversions": 1} for _ in range(3)),
    ]
    path = _csv(tmp_path / "m.csv", rows)
    for sort_by in ("conversions", "cvr", "ctr", "clicks"):
        result = metrics.analyze(path, sort_by=sort_by)
        dimension = result["by_hook_style"]
        assert _keys(dimension["ranked"]) == ["problem"]
        assert _keys(dimension["insufficient"]) == ["number"]
        best = result["recommendations"]["hook_style"]
        assert best is not None and best["key"] == "problem" and best["comparable"] is False
    # 既定の auto でも、比較できる成約の区分が2つあれば、記録不足の区分は順位に入らない。
    more: list[dict[str, object]] = [{"hook_style": "checklist", "conversions": 2}] * 3
    auto = metrics.analyze(_csv(tmp_path / "auto.csv", rows + more))
    assert auto["by_hook_style"]["effective_sort_by"] == "conversions"
    assert _keys(auto["by_hook_style"]["ranked"]) == ["checklist", "problem"]
    weak = dimension["insufficient"][0]
    assert weak["samples"] == 3 and weak["recorded"]["conversions"] == 1
    # 平均の分母は、その指標を記録した行だけ。未記録は 0 とみなさない。
    assert weak["values"]["conversions"] == 50.0
    assert weak["totals"]["revenue"] is None and weak["values"]["revenue"] is None
    # スコアにも、記録が足りない成約とクリックは加わらない。
    assert weak["values"]["score"] == pytest.approx(0.005 * 100)
    assert result["caveat"] == "集計結果は相関であり因果関係を示すものではありません"


@pytest.mark.parametrize(
    ("first", "second", "metric", "comparable"),
    [
        (
            {"conversions": 1, "link_clicks": 9},
            {"conversions": 2, "link_clicks": 1},
            "conversions",
            True,
        ),
        ({"conversions": 1, "link_clicks": 9}, {"link_clicks": 1}, "clicks", True),
        ({"bookmarks": 5}, {"bookmarks": 1, "link_clicks": 1}, "bookmarks", True),
        ({}, {}, "impressions", True),
        ({"conversions": 1, "impressions": ""}, {"impressions": ""}, "conversions", False),
    ],
)
def test_g5_auto_picks_the_first_comparable_metric(
    tmp_path: Path,
    first: dict[str, object],
    second: dict[str, object],
    metric: str,
    comparable: bool,
) -> None:
    rows = [{"cta_slot": "reply", **first}] * 3 + [{"cta_slot": "none", **second}] * 3
    result = metrics.analyze(_csv(tmp_path / "m.csv", rows))
    assert result["by_cta_slot"]["effective_sort_by"] == metric
    best = result["recommendations"]["cta_slot"]
    assert best is not None
    assert (best["sort_by"], best["comparable"]) == (metric, comparable)


def test_g5_no_data_falls_back_to_impressions(tmp_path: Path) -> None:
    for path in (tmp_path / "missing.csv", _csv(tmp_path / "m.csv", [{"hook_style": "a"}])):
        result = metrics.analyze(path)
        assert result["by_hook_style"]["effective_sort_by"] == "impressions"
        assert result["by_hook_style"]["ranked"] == []
        assert set(result["recommendations"].values()) == {None}


def test_s8_ties_are_deterministic_regardless_of_row_order(tmp_path: Path) -> None:
    rows: list[dict[str, object]] = [
        *({"hook_style": "b", "conversions": 1} for _ in range(3)),
        *({"hook_style": "a", "conversions": 1} for _ in range(3)),
        *({"hook_style": "more-samples", "conversions": 1} for _ in range(3)),
        {"hook_style": "more-samples"},
        *({"hook_style": "more-records", "conversions": 1} for _ in range(4)),
        *({"hook_style": "best", "conversions": 2} for _ in range(3)),
    ]
    expected = ["best", "more-records", "more-samples", "a", "b"]
    for index, ordered in enumerate((rows, rows[::-1], rows[5:] + rows[:5])):
        result = metrics.analyze(_csv(tmp_path / f"{index}.csv", ordered))
        assert _keys(result["by_hook_style"]["ranked"]) == expected
        best = result["recommendations"]["hook_style"]
        assert best is not None and best["tied"] is False
    tied = metrics.analyze(_csv(tmp_path / "tied.csv", rows[:6]))["recommendations"]["hook_style"]
    assert tied is not None and (tied["key"], tied["tied"]) == ("a", True)


def test_s8_blank_attribution_rows_are_counted_separately(tmp_path: Path) -> None:
    rows: list[dict[str, object]] = [
        {"hook_style": "a", "post_hour_jst": 0},
        {"cta_slot": "none", "post_hour_jst": "08"},
        {"impressions": 400},
    ]
    result = metrics.analyze(_csv(tmp_path / "m.csv", rows), min_samples=1)
    assert result["total_rows"] == 3 and result["totals"]["impressions"] == 600
    counts = {
        name: (dimension["tagged_rows"], dimension["untagged_rows"])
        for name, dimension in (
            ("hook", result["by_hook_style"]),
            ("cta", result["by_cta_slot"]),
            ("slot", result["by_time_slot"]),
            ("hour", result["by_hour_jst"]),
        )
    }
    assert counts == {"hook": (1, 2), "cta": (1, 2), "slot": (2, 1), "hour": (2, 1)}
    assert sorted(_keys(result["by_hour_jst"]["ranked"])) == ["00", "08"]
    # 旧形式（8列）の CSV でも、すべて属性なしとして集計できる。
    old = tmp_path / "old.csv"
    old.write_text(f"{OLD_HEADER}\n2026-11-01,B,p,300,7,,4,\n", encoding="utf-8")
    assert metrics.analyze(old)["by_hook_style"]["untagged_rows"] == 1


def test_time_slots_cover_every_hour() -> None:
    slots = [metrics.time_slot(hour) for hour in range(24)]
    assert slots == (
        ["22-01"] * 2
        + ["02-05"] * 4
        + ["06-09"] * 4
        + ["10-13"] * 4
        + ["14-17"] * 4
        + ["18-21"] * 4
        + ["22-01"] * 2
    )


def test_analyze_filters_by_plan_and_period(tmp_path: Path) -> None:
    rows: list[dict[str, object]] = [
        {"date": "2027-01-01", "plan": "A"},
        {"date": "2027-01-02"},
        {"date": "2027-01-03"},
    ]
    path = _csv(tmp_path / "m.csv", rows)
    day = date(2027, 1, 2)
    assert metrics.analyze(path)["total_rows"] == 3
    assert metrics.analyze(path, plan="N")["total_rows"] == 2
    assert metrics.analyze(path, start=day)["total_rows"] == 2
    assert metrics.analyze(path, end=day)["total_rows"] == 2
    assert metrics.analyze(path, "N", day, day)["total_rows"] == 1


# --- G6 / G8 / G12 / S7: CSV の互換性と検証 -----------------------------------


def _base_add(*extra: str) -> list[str]:
    return ["metrics", "add", "--date", "2027-01-02", "--impressions", "420", *extra]


def test_g6_plan_n_does_not_change_judge_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    path = Path("metrics/metrics.csv")
    path.parent.mkdir()
    rows = [f"2027-01-{day:02d},{plan},p,200,5,10,2," for day in range(1, 31) for plan in "AB"]
    path.write_text("\n".join([OLD_HEADER, *rows]) + "\n", encoding="utf-8")

    def judge_all() -> list[tuple[int, str]]:
        outputs = []
        for plan in "AB":
            for option in ([], ["--json"]):
                code = _run(
                    monkeypatch,
                    *["metrics", "judge", "--plan", plan, "--start", "2027-01-01"],
                    *["--today", "2027-01-30", *option],
                )
                outputs.append((code, capsys.readouterr().out))
        return outputs

    before = judge_all()
    assert [code for code, _ in before] == [1, 1, 1, 1]
    for _ in range(5):
        arguments = _base_add("--plan", "N", "--likes", "15", "--link-clicks", "20")
        arguments += ["--conversions", "2", "--revenue-jpy", "1960", "--hook-style", "checklist"]
        arguments += ["--cta-slot", "reply", "--post-hour-jst", "20"]
        assert _run(monkeypatch, *arguments) == 0
    capsys.readouterr()
    assert judge_all() == before
    header = path.read_text(encoding="utf-8").splitlines()[0]
    assert header.split(",")[:8] == OLD_HEADER.split(",")
    assert set(header.split(",")) == set(metrics.FIELDS)
    with pytest.raises(SystemExit) as error:
        _run(monkeypatch, "metrics", "judge", "--plan", "N", "--start", "2027-01-01")
    assert error.value.code == 2


@pytest.mark.parametrize("columns", [8, 10])
def test_g8_old_csv_with_blank_lines_is_unchanged(tmp_path: Path, columns: int) -> None:
    extra = ",link_clicks,conversions" if columns == 10 else ""
    tail = ",3,1" if columns == 10 else ""
    row = f"2026-11-01,B,p,300,200,,3,x{tail}"
    plain = tmp_path / "plain.csv"
    blank = tmp_path / "blank.csv"
    plain.write_text(f"{OLD_HEADER}{extra}\n{row}\n{row}\n", encoding="utf-8")
    original = f"{OLD_HEADER}{extra}\n\n{row}\n\n\n{row}\n\n"
    blank.write_text(original, encoding="utf-8")
    day = date(2026, 11, 1)
    for path in (plain, blank):
        metrics.add(path, {"date": "2026-11-02", "plan": "B", "impressions": "100"})
    # 新しい列を記録しない限り、既存の見出しと行には触れない。
    assert blank.read_bytes().startswith(original.encode())
    assert metrics.read(plain) == metrics.read(blank)
    assert len(metrics.read(blank)) == 3
    results = [metrics.judge(path, "B", day, 30, day, Config()) for path in (plain, blank)]
    assert results[0] == results[1]


@pytest.mark.parametrize("row", ["2026-11-02,B,p", "2026-11-02,B,p,300,200,,3,x,9", "  "])
def test_g8_column_mismatch_reports_the_starting_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], row: str
) -> None:
    monkeypatch.chdir(tmp_path)
    path = Path("metrics/metrics.csv")
    path.parent.mkdir()
    # 2〜4行目は改行を含む1レコード、5行目は空行なので、問題の行は6行目。
    original = f'{OLD_HEADER}\n2026-11-01,B,p,300,200,,3,"メモ\n2行目\n3行目"\n\n{row}\n'
    path.write_text(original, encoding="utf-8")
    for arguments in (
        ["metrics", "analyze"],
        ["metrics", "judge", "--plan", "B", "--start", "2026-11-01"],
        _base_add("--plan", "B"),
        _base_add("--plan", "B", "--likes", "3"),
    ):
        assert _run(monkeypatch, *arguments) == 1
        error = capsys.readouterr().err
        assert "6行目の列数が不正です" in error and "Traceback" not in error
    assert path.read_text(encoding="utf-8") == original


def test_s7_multiline_record_errors_point_to_its_first_line(tmp_path: Path) -> None:
    path = tmp_path / "m.csv"
    header = ",".join(metrics.FIELDS)
    good = '2027-01-02,N,p,1,,,,"a\nb",,,,,,,'
    bad = '2027-01-02,N,p,1,,,,"c\r\nd\ne",,,,,,24,'
    path.write_text(f"{header}\n{good}\n\n{bad}\n", encoding="utf-8", newline="")
    with pytest.raises(ValueError, match="の5行目が不正です: post_hour_jst"):
        metrics.analyze(path)
    path.write_text(f'{header}\n{good}\n2027-01-02,N,p,1,,,,"閉じ忘れ\nx\n', encoding="utf-8")
    with pytest.raises(ValueError, match="読み取れません（4行目から）"):
        metrics.analyze(path)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("date", "20270102"),
        ("date", "2027-02-30"),
        ("date", ""),
        ("plan", "n"),
        ("plan", ""),
        ("impressions", "-1"),
        ("impressions", "1_0"),
        ("bookmarks", "１０"),
        ("followers", " 5"),
        ("link_clicks", "1.5"),
        ("conversions", str(10**12 + 1)),
        ("revenue_jpy", "9" * 5000),
        ("likes", "abc"),
        ("hook_style", "Problem"),
        ("hook_style", "a\n"),
        ("hook_style", "a" * 33),
        ("hook_style", "=cmd"),
        ("cta_slot", "Reply"),
        ("post_hour_jst", "24"),
        ("post_hour_jst", "-1"),
    ],
)
def test_g12_invalid_values_exit_1_with_line_number(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    value: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    path = _csv(Path("metrics/metrics.csv"), [{}, {name: value}])
    before = path.read_bytes()
    # 集計の対象外になる行でも検証する。
    assert _run(monkeypatch, "metrics", "analyze", "--start", "2030-01-01") == 1
    error = capsys.readouterr().err
    assert re.search(rf"3行目が不正です: {name} は", error)
    row = {"date": "2027-01-02", "plan": "N", "impressions": "1", name: value}
    with pytest.raises(ValueError, match=f"{name} は"):
        metrics.add(path, row)
    assert path.read_bytes() == before


def test_g12_boundary_values_are_accepted(tmp_path: Path) -> None:
    rows: list[dict[str, object]] = [
        {"likes": 10**12, "post_hour_jst": 23, "hook_style": "a" * 32},
        {"likes": "0" * 5000, "post_hour_jst": 0, "hook_style": "0_-"},
    ]
    result = metrics.analyze(_csv(tmp_path / "m.csv", rows), min_samples=1)
    assert result["totals"]["likes"] == 10**12


def test_analyze_cli_output_exit_codes_and_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert _run(monkeypatch, "metrics", "analyze") == 0
    assert "対象: 0件" in capsys.readouterr().out
    assert not Path("metrics").exists()
    rows: list[dict[str, object]] = [
        *({"hook_style": "number", "conversions": 2, "post_hour_jst": 20} for _ in range(3)),
        *({"hook_style": "problem", "conversions": 1, "post_hour_jst": 21} for _ in range(3)),
        {"hook_style": "checklist", "conversions": 99},
    ]
    path = _csv(Path("metrics/metrics.csv"), rows)
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    assert _run(monkeypatch, "metrics", "analyze", "--plan", "N") == 0
    text = capsys.readouterr().out
    assert "集計結果は相関であり因果関係を示すものではありません" in text
    assert "■ フック型（並べ替え: conversions、属性なし: 0件）" in text
    assert "1. number: 平均成約 2.00（記録 3 件）、投稿 3 件" in text
    assert "参考（記録不足）: checklist: 平均成約 99.00（記録 1 件）" in text
    assert "首位: number\n" in text and "（比較対象が1区分のみ）" in text
    assert "判定保留" in text
    assert _run(monkeypatch, "metrics", "analyze", "--json", "--sort-by", "cvr") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["sort_by"] == "cvr" and payload["by_hook_style"]["ranked"] == []
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before

    for bad in ("0", "-1", "1_0", "abc", "1.5"):
        with pytest.raises(SystemExit) as error:
            _run(monkeypatch, "metrics", "analyze", "--min-samples", bad)
        assert error.value.code == 2
    for bad_count in (0, -1):
        with pytest.raises(ValueError, match="1以上"):
            metrics.analyze(path, min_samples=bad_count)
    arguments = ["metrics", "analyze", "--start", "2027-01-03", "--end", "2027-01-02"]
    assert _run(monkeypatch, *arguments) == 1
    assert _run(monkeypatch, "--queue-dir", "q", "metrics", "analyze") == 1
    assert _run(monkeypatch, "metrics", "analyze", "--queue-dir", "q") == 1
    assert "--queue-dir を指定できません" in capsys.readouterr().err


# --- CLI: note と queue の連携 ------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [["note", "draft", "--article", "016"], ["note", "daily", "--source", "src"]],
)
def test_note_commands_accept_queue_dir_in_both_positions(cmd: list[str]) -> None:
    cli = parser()
    assert _resolve_queue_dir(cli.parse_args(cmd)) == Path("queue")
    assert _resolve_queue_dir(cli.parse_args(["--queue-dir", "q", *cmd])) == Path("q")
    assert _resolve_queue_dir(cli.parse_args([*cmd, "--queue-dir", "q"])) == Path("q")
    with pytest.raises(ValueError, match="異なるディレクトリ"):
        _resolve_queue_dir(cli.parse_args(["--queue-dir", "a", *cmd, "--queue-dir", "b"]))


def test_note_cli_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _daily_source(tmp_path / "src")
    common = ["--source", "src", "--date", "2027-01-02", "--queue-dir", "alt"]
    draft_args = ["note", "draft", "--article", "016", "--note-url", NOTE_URL, *common]
    assert _run(monkeypatch, *draft_args) == 0
    assert _run(monkeypatch, *draft_args) == 1
    assert "既に存在します" in capsys.readouterr().err
    draft_id = next(Path("alt").glob("note-*.json")).stem
    assert _run(monkeypatch, "note", "daily", "--channel", "threads", *common) == 0
    capsys.readouterr()
    assert _run(monkeypatch, "queue", "list", "--kind", "note", "--queue-dir", "alt") == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2 and all(line.endswith("note  016-first") for line in lines)
    assert _run(monkeypatch, "queue", "approve", draft_id, "--queue-dir", "alt") == 0
    assert _run(monkeypatch, "publish", draft_id, "--queue-dir", "alt") == 0
    assert Path(f"outbox/x/{draft_id}.html").is_file()
    assert _run(monkeypatch, "note", "draft", "--article", "001\n", *common) == 1


def test_list_label_falls_back_to_note_slug() -> None:
    assert _list_label({"meta": {"note_slug": "016-plans"}}) == "016-plans"


# --- G9 / P2-2: xtext の境界 --------------------------------------------------


@pytest.mark.parametrize(
    ("text", "weighted", "cert"),
    [
        ("合計-t.ID", 9, 28),
        ("한-t.ID)", 8, 27),
        ("です.x.com(,", 12, 30),
        ("ü.de", 5, 23),
        ("café.com", 9, 23),
        ("münchen.de/path", 16, 23),
        ("合計-ü.de", 10, 28),
        ("t.deü", 6, 25),
        ("-a.com", 6, 6),
        ("-ü.de", 6, 6),
        ("×.com", 6, 6),
        ("÷.de", 5, 5),
        ("SELECT s.name_kana, s.id_no FROM s", 34, 70),
        ("foo" + "@" + "ü.de", 9, 9),
    ],
)
def test_g9_latin_extended_and_non_ascii_boundaries(text: str, weighted: int, cert: int) -> None:
    assert weighted_length(text) == weighted
    assert cert_weighted_length(text) == cert


@pytest.mark.parametrize("unit", ["あ-", "ü-", "あ.", "ü.", "a.ü.", "あ-a.", "-", "é.de/"])
def test_g9_bare_domain_matching_is_linear(unit: str) -> None:
    payload = (unit * 20_000)[:20_000]
    start = time.perf_counter()
    cert_weighted_length(payload)
    has_auto_link(payload)
    defang_bare_domains(payload)
    assert time.perf_counter() - start < 1.0


# --- P2-1: 既存コードの mutation 検知 -----------------------------------------


def test_p2_1_cert_final_pack_uses_bare_domain_measure(tmp_path: Path) -> None:
    question: queue.Draft = {
        "id": "pack-sim",
        "topic": "sql",
        "type": "mcq",
        "status": "verified",
        "origin": "original",
        "question": "あ" * 90,
        "code": " ".join(["t.ID"] * 6),
        "choices": ["ア", "イ", "ウ", "エ"],
        "answer": 0,
        "choiceNotes": ["い" * 60 + " t.ID t.ID t.ID"] * 4,
        "explanation": "う" * 60,
    }
    root = tmp_path / "source/content/fe"
    (root / "questions").mkdir(parents=True)
    (root / "exam.json").write_text('{"shortName":"FE"}', encoding="utf-8")
    (root / "questions/q.json").write_text(json.dumps([question]), encoding="utf-8")
    draft = make_cert_daily(tmp_path / "source", "fe", DAY, tmp_path / "queue", Config())
    for name in ("posts", "answer_posts"):
        posts = cast(list[str], draft[name])
        assert any("t.ID" in post for post in posts)
        assert [
            cert_weighted_length(post) for post in posts if cert_weighted_length(post) > LIMIT
        ] == []


def test_p2_1_qa_read_db_opens_sqlite_readonly_uri(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "articles.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        "CREATE TABLE sources (id INTEGER, name TEXT, language TEXT);"
        "CREATE TABLE articles (guid TEXT, title TEXT, url TEXT, source_id INTEGER,"
        " published_at INTEGER, tags_json TEXT);"
        "INSERT INTO sources VALUES (1, 'S', 'ja');"
        "INSERT INTO articles VALUES ('g', '題名', 'https://example.org/a', 1, 1798848000, '[]');"
    )
    connection.close()
    calls: list[tuple[str, bool]] = []
    real_connect = sqlite3.connect

    def spy(database: str, *, uri: bool = False) -> sqlite3.Connection:
        calls.append((database, uri))
        return real_connect(database, uri=uri)

    monkeypatch.setattr(qa.sqlite3, "connect", spy)
    assert [article.guid for article in qa.read_db(path)] == ["g"]
    assert len(calls) == 1
    database, uri = calls[0]
    assert uri is True and database.endswith("articles.db?mode=ro")


# --- P2-6 / G13: 文書と安全境界 -----------------------------------------------


def test_p2_6_documents_match_the_implementation() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    agents = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    workflow = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "scripts/scan_secrets.py" in workflow
    actions = readme.split("## GitHub Actions")[1].split("\n## ")[0]
    assert "scripts/scan_secrets.py" in actions
    assert "uv run python scripts/scan_secrets.py" in agents.split("## 必須チェック")[1]
    assert "Threads の投稿 URL" in agents and "Threads の投稿 URL" in readme
    for command in ("note draft", "note daily", "metrics analyze", "--plan N"):
        assert command in readme
    for text in ("`--li`", "`--post`", "公開済みであることを確認", "相関であり因果関係", "NFD"):
        assert text in readme
    assert "`note daily/draft`" in agents and "`metrics add/judge/analyze`" in agents


def test_g13_runtime_stays_offline_and_dependency_free() -> None:
    project = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "\ndependencies = []\n" in project
    source = (REPO_ROOT / "src/sns_draft_queue/note.py").read_text(encoding="utf-8")
    assert not re.search(r"^(?:import|from) (?:urllib|http|socket|subprocess)", source, re.M)
