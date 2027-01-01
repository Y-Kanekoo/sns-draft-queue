"""問題ページ URL、コードの行境界分割、既定の表記の回帰テスト。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import cast

import pytest

from sns_draft_queue.ai_hub import import_items
from sns_draft_queue.cert import make_daily
from sns_draft_queue.config import Config, load_config
from sns_draft_queue.queue import Draft, list_drafts
from sns_draft_queue.xtext import LIMIT, pack_blocks, weighted_length

DAY = date(2026, 11, 1)
UTM = "utm_source=x&utm_medium=social&utm_campaign=daily_question&utm_content="
# cert-study の src/shared/seo.ts にある FORBIDDEN_LEGAL_WORDS と同じ語。
FORBIDDEN_LEGAL_WORDS = ("公認", "認定", "準拠", "対応", "公式")
# 実データのうち、コードの1行目から字下げされている問題。
AP_A_0100: Draft = {
    "id": "ap-a-0100",
    "question": "作業X、Y、Zを担当者P、Q、Rへ一対一で割り当てる。所要時間は下表のとおりで、合計時間を最小にする。最小値はどれか。",
    "choices": ["8時間", "11時間", "13時間", "10時間"],
    "answer": 3,
    "code": "        X  Y  Z\nP       3  4  8\nQ       2  6  5\nR       7  3  4",
}
NESTED_CODE = "\n".join(
    [
        "○整数型: countPairs(整数型の二次元配列: table, 整数型: target)",
        "  整数型: count ← 0",
        "  for (row を 1 から tableの行数 まで 1 ずつ増やす)",
        "    for (column を 1 から tableの列数 まで 1 ずつ増やす)",
        "      if (table[row, column] が target と等しい)",
        "        count ← count ＋ 1",
        "",
        "        // 見つかった位置を記録して、次の列の確認に進む",
        "        record(row, column)",
        "      endif",
        "    endfor",
        "  endfor",
        "  return count",
    ]
)


def make_cert(tmp_path: Path, config: Config | None = None, **overrides: object) -> Draft:
    """1問だけの cert-study を作り、その問題の下書きを返す。"""
    question: Draft = {
        "id": "fe-a-0001",
        "topic": "t",
        "type": "mcq",
        "status": "verified",
        "origin": "original",
        "question": "正しいものはどれか。",
        "choices": ["ア", "イ", "ウ", "エ"],
        "answer": 0,
        "choiceNotes": ["正しい。", "誤り。", "誤り。", "誤り。"],
        "explanation": "アが正しい。",
        **overrides,
    }
    root = tmp_path / "source/content/fe"
    (root / "questions").mkdir(parents=True, exist_ok=True)
    (root / "exam.json").write_text('{"shortName":"FE"}', encoding="utf-8")
    (root / "questions/q.json").write_text(
        json.dumps([question], ensure_ascii=False), encoding="utf-8"
    )
    return make_daily(tmp_path / "source", "fe", DAY, tmp_path / "unused", config or Config())


def posts_in(draft: Draft, key: str = "posts") -> list[str]:
    return cast(list[str], draft[key])


def link_in(draft: Draft) -> str:
    links = [w for post in posts_in(draft) for w in post.split() if w.startswith("http")]
    assert len(links) == 1
    return links[0]


def assert_code_kept(draft: Draft, code: str) -> None:
    """空行以外の全行が、字下げを含めて元の順序で投稿に残っている。"""
    posts = posts_in(draft)
    remaining = iter([line for post in posts for line in post.split("\n")])
    for line in code.splitlines():
        if line.strip():
            assert line in remaining, f"コードの行が欠けています: {line!r}"
    assert_posts_valid(posts + posts_in(draft, "answer_posts"))


def assert_posts_valid(posts: list[str]) -> None:
    assert all(post.strip() and not post.startswith("\n") for post in posts)
    assert all(weighted_length(post) <= LIMIT for post in posts)


# --- cert_url_style ---------------------------------------------------------


def test_url_styles(tmp_path: Path) -> None:
    host = "https://fe-study.ykanekoo.workers.dev"
    assert link_in(make_cert(tmp_path)) == f"{host}/q/fe-a-0001?{UTM}fe-a-0001"
    app = make_cert(tmp_path, Config(cert_url_style="app"))
    assert link_in(app) == f"{host}?{UTM}fe-a-0001"


@pytest.mark.parametrize(
    ("app_url", "base", "query"),
    [
        ("https://x.example", "https://x.example", ""),
        ("https://x.example/", "https://x.example", ""),
        ("https://x.example/sub//", "https://x.example/sub", ""),
        ("https://x.example/?a=1#frag", "https://x.example", "a=1&"),
        ("https://x.example/sub/?a=1&utm_source=old#top", "https://x.example/sub", "a=1&"),
        ("https://x.example?utm_content=1&utm_content=2&b=", "https://x.example", "b=&"),
        ("http://x.example:8080/?a=1&a=2", "http://x.example:8080", "a=1&a=2&"),
    ],
)
def test_app_url_is_normalized(tmp_path: Path, app_url: str, base: str, query: str) -> None:
    for style, path in (("ssr", "/q/fe-a-0001"), ("app", "")):
        config = Config(apps={"fe": app_url}, cert_url_style=style)
        assert link_in(make_cert(tmp_path, config)) == f"{base}{path}?{query}{UTM}fe-a-0001"


def test_question_id_is_quoted_in_path(tmp_path: Path) -> None:
    link = link_in(make_cert(tmp_path, id="a/b?c#d"))
    assert link.endswith(f"/q/a%2Fb%3Fc%23d?{UTM}a%2Fb%3Fc%23d")


@pytest.mark.parametrize("app_url", ["ftp://x.example", "https://user@localhost", "x.example", ""])
def test_invalid_app_url_is_rejected(tmp_path: Path, app_url: str) -> None:
    with pytest.raises(ValueError, match="apps.fe"):
        make_cert(tmp_path, Config(apps={"fe": app_url}))


@pytest.mark.parametrize("value", ["invalid", "", "SSR", "ssr ", None, True, ["ssr"]])
def test_direct_config_rejects_invalid_style(tmp_path: Path, value: object) -> None:
    with pytest.raises(ValueError, match="cert_url_style"):
        Config(cert_url_style=cast(str, value))
    # 生成時の検査を通らずに値が変わっても、別の URL に読み替えない。
    config = Config()
    object.__setattr__(config, "cert_url_style", value)
    with pytest.raises(ValueError, match="cert_url_style"):
        make_cert(tmp_path, config)


@pytest.mark.parametrize(
    ("toml", "reason"),
    [
        ('[display]\ncert_url_style = "invalid"', "cert_url_style は ssr / app"),
        ('[display]\ncert_url_style = ""', "cert_url_style は ssr / app"),
        ('[display]\ncert_url_style = "SSR"', "cert_url_style は ssr / app"),
        ("[display]\ncert_url_style = true", "cert_url_style は文字列"),
        ('[display]\ncert_url_style = ["ssr"]', "cert_url_style は文字列"),
        ('[apps]\ncert_url_style = "ssr"', "未知のキーがあります: apps.cert_url_style"),
        ('cert_url_style = "ssr"', "未知のキーがあります: cert_url_style"),
    ],
)
def test_toml_rejects_invalid_style(tmp_path: Path, toml: str, reason: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(toml + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=reason):
        load_config(path)


@pytest.mark.parametrize("style", ["ssr", "app"])
def test_toml_accepts_valid_style(tmp_path: Path, style: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f'[display]\ncert_url_style = "{style}"\n', encoding="utf-8")
    assert load_config(path).cert_url_style == style


def test_default_labels_avoid_forbidden_legal_words() -> None:
    config = Config()
    labels = (config.original_label, config.app_label, config.ai_label, config.answer_hint)
    assert not [word for word in FORBIDDEN_LEGAL_WORDS if word in "".join(labels)]


# --- コードと改行 -----------------------------------------------------------


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_long_code_is_split_at_line_boundaries(tmp_path: Path, newline: str) -> None:
    assert weighted_length(NESTED_CODE) > LIMIT
    draft = make_cert(tmp_path, code=NESTED_CODE.replace("\n", newline))
    assert_code_kept(draft, NESTED_CODE)


def test_first_code_line_keeps_indentation(tmp_path: Path) -> None:
    code = cast(str, AP_A_0100["code"])
    draft = make_cert(tmp_path, **AP_A_0100)
    assert_code_kept(draft, code)
    assert any(code in post for post in posts_in(draft))
    assert code in cast(str, cast(Draft, draft["meta"])["diagram_text"])


def test_short_code_stays_in_one_post(tmp_path: Path) -> None:
    code = "\n  if (x > 0)\n\n    return x  \n  endif\n\n"
    draft = make_cert(tmp_path, question="問" * 130 + "。", code=code)
    assert any("  if (x > 0)\n\n    return x  \n  endif" in post for post in posts_in(draft))
    assert_posts_valid(posts_in(draft))


@pytest.mark.parametrize("code", ["", "  ", " \n\t\r\n "])
def test_blank_code_is_ignored(tmp_path: Path, code: str) -> None:
    assert posts_in(make_cert(tmp_path, code=code)) == posts_in(make_cert(tmp_path))


@pytest.mark.parametrize("newline", ["\n", "\n\n", "\r\n"])
def test_long_question_never_starts_post_with_newline(tmp_path: Path, newline: str) -> None:
    sentence = "条件" * 50 + "。"
    draft = make_cert(tmp_path, question=newline.join([sentence] * 4))
    assert "".join(posts_in(draft)).count(sentence) == 4
    assert_posts_valid(posts_in(draft))


def test_pack_blocks_skips_blank_units() -> None:
    assert pack_blocks(["", " \n ", "\n  a\n    b \n"]) == ["  a\n    b"]
    sentence = "文" * 130 + "。"
    assert pack_blocks([f"{sentence}\n\n{sentence}"]) == [sentence, sentence]


def test_hub_split_keeps_text_and_disclosure(tmp_path: Path) -> None:
    sentence = "料金と機能を比較した。" * 9
    item = {
        "id": "tool-a",
        "text": "\n".join([sentence] * 4),
        "url": "https://example.org/a",
        "hashtags": ["#PR"],
        "is_pr": True,
    }
    source = tmp_path / "hub.json"
    source.write_text(json.dumps([item], ensure_ascii=False), encoding="utf-8")
    assert import_items(tmp_path / "queue", source, DAY, Config()).rejected == []
    posts = posts_in(list_drafts(tmp_path / "queue")[0])
    assert len(posts) > 1
    assert all("#PR" in post for post in posts)
    assert "".join("".join(posts).split()).replace("#PR", "") == sentence * 4 + item["url"]
    assert_posts_valid(posts)
