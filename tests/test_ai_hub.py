from __future__ import annotations

import io
import json
import socket
import stat
import sys
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from sns_draft_queue import feeds
from sns_draft_queue.ai_hub import (
    ImportResult,
    import_items,
    make_radar_weekly,
    read_radar,
    with_utm,
)
from sns_draft_queue.cli import main
from sns_draft_queue.compliance import PROHIBITED_PHRASES, find_prohibited, has_disclosure
from sns_draft_queue.config import Config, load_config
from sns_draft_queue.metrics import add, judge, read
from sns_draft_queue.queue import (
    PLACEHOLDER,
    create_draft,
    edit,
    list_drafts,
    load,
    save_new,
    transition,
)
from sns_draft_queue.xtext import weighted_length

FEED = Path(__file__).parent / "fixtures/ai-radar-feed.xml"
TODAY = date(2026, 11, 1)
OLD_HEADER = "date,plan,post_id,impressions,app_uu,followers,bookmarks,note"


def hub_item(**overrides: object) -> dict[str, object]:
    item: dict[str, object] = {
        "id": "tool-a",
        "text": "公式情報をもとにAIツールの料金を比較しました。",
        "url": "https://example.org/hub/tool-a",
        "source_urls": ["https://example.org/official/pricing"],
        "is_pr": False,
        "has_affiliate": False,
        "hashtags": ["AIツール"],
        "channel": "x",
        "scheduled_date": "2026-11-03",
    }
    return {**item, **overrides}


def run_import(
    tmp_path: Path, payload: object, config: Config | None = None, today: date = TODAY
) -> ImportResult:
    source = tmp_path / "sns_queue.json"
    source.write_text(json.dumps(payload), encoding="utf-8")
    return import_items(tmp_path / "queue", source, today, config or Config())


def resolve_to(*addresses: str) -> object:
    def resolve(host: str, port: object, type: int = 0) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, type, 6, "", (address, port or 443)) for address in addresses]

    return resolve


def edit_posts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, draft_id: str, old: str, new: str
) -> None:
    """人がエディタで文面を置き換えた状態を再現する。"""
    editor = tmp_path / "replace.py"
    editor.write_text(
        "import pathlib,sys\np=pathlib.Path(sys.argv[1])\n"
        f"s=p.read_text(encoding='utf-8')\nassert {old!r} in s\n"
        f"p.write_text(s.replace({old!r}, {new!r}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EDITOR", f"{sys.executable} {editor}")
    edit(tmp_path / "queue", draft_id)


def run_cli(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["sns-queue", *args])
    return main()


@pytest.mark.parametrize("wrapped", [False, True])
def test_import_creates_pending_draft(tmp_path: Path, wrapped: bool) -> None:
    # 入力側が承認済みを名乗っても、人間の承認前の状態で入れる。
    items = [hub_item(status="approved")]
    result = run_import(tmp_path, {"items": items} if wrapped else items)
    assert len(result.imported) == 1
    assert result.rejected == []
    draft = load(tmp_path / "queue", result.imported[0])
    assert draft["status"] == "pending"
    assert draft["kind"] == "ai-hub"
    assert draft["date"] == "2026-11-03"
    assert draft["posts"] == [
        "公式情報をもとにAIツールの料金を比較しました。\nhttps://example.org/hub/tool-a\n#AIツール"
    ]
    assert draft["meta"] == {
        "source": "ai_tool_hub",
        "hub_id": "tool-a",
        "url": "https://example.org/hub/tool-a",
        "source_urls": ["https://example.org/official/pricing"],
        "is_pr": False,
        "has_affiliate": False,
        "scheduled_date": "2026-11-03",
    }


def test_import_accepts_slug_body_and_missing_optional_fields(tmp_path: Path) -> None:
    result = run_import(tmp_path, [{"slug": "minimal", "body": "最小の項目です。"}])
    draft = load(tmp_path / "queue", result.imported[0])
    assert draft["posts"] == ["最小の項目です。"]
    assert draft["date"] == TODAY.isoformat()
    assert draft["meta"]["hub_id"] == "minimal"


def test_url_and_hashtags_are_not_repeated(tmp_path: Path) -> None:
    text = "詳細 https://example.org/hub/tool-a #AI"
    result = run_import(
        tmp_path,
        [
            hub_item(text=text, hashtags="#AI ＃AI"),
            # 前方一致するだけの URL やタグは、記載済みとして扱わない。
            hub_item(
                id="tool-b",
                text="一覧 https://example.org/hub/tool-a/list #AIツール",
                hashtags=["AI"],
            ),
        ],
    )
    first, second = (load(tmp_path / "queue", item)["posts"] for item in result.imported)
    assert first == [text]
    assert second == [
        "一覧 https://example.org/hub/tool-a/list #AIツール\nhttps://example.org/hub/tool-a\n#AI"
    ]


def test_scheduled_datetime_is_converted_to_jst(tmp_path: Path) -> None:
    result = run_import(tmp_path, [hub_item(scheduled_date="2026-11-02T20:00:00+00:00")])
    assert load(tmp_path / "queue", result.imported[0])["date"] == "2026-11-03"


def test_reimport_is_idempotent_and_keeps_human_changes(tmp_path: Path) -> None:
    queue = tmp_path / "queue"
    item = hub_item(scheduled_date=None)
    first = run_import(tmp_path, [item, item, hub_item(id="same-text", scheduled_date=None)])
    # 同一IDに加え、別IDでも投稿文が同じものは重複とみなす。
    assert (len(first.imported), first.duplicates) == (1, 2)
    transition(queue, first.imported[0], "rejected", "見送り")
    # 日付が変わって ID の日付部分が変わる場合も、本文が更新された場合も再追加しない。
    again = run_import(
        tmp_path,
        [item, hub_item(scheduled_date=None, text="更新後の本文")],
        today=date(2026, 11, 9),
    )
    assert (again.imported, again.duplicates) == ([], 2)
    assert [draft["status"] for draft in list_drafts(queue)] == ["rejected"]


@pytest.mark.parametrize("phrase", PROHIBITED_PHRASES)
def test_fabricated_claims_are_rejected(tmp_path: Path, phrase: str) -> None:
    result = run_import(tmp_path, [hub_item(text=f"このツール、{phrase}。#PR", is_pr=True)])
    assert result.imported == []
    assert phrase in result.rejected[0][1]
    assert list_drafts(tmp_path / "queue") == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"text": "使っ て\nみた感想"},
        {"text": "使って\u200bみた感想"},
        {"hashtags": ["使ってみた"]},
        {"text": None, "body": "買ってよかったツール"},
    ],
)
def test_prohibited_phrase_variants_are_rejected(
    tmp_path: Path, overrides: dict[str, object]
) -> None:
    result = run_import(tmp_path, [hub_item(**overrides)])
    assert "禁止表現" in result.rejected[0][1]


@pytest.mark.parametrize("flag", ["is_pr", "has_affiliate"])
def test_sponsored_item_requires_disclosure(tmp_path: Path, flag: str) -> None:
    result = run_import(
        tmp_path,
        [
            hub_item(**{flag: True}),
            hub_item(id="tool-b", hashtags=["PR", "AIツール"], **{flag: True}),
        ],
    )
    assert len(result.imported) == 1
    assert len(result.rejected) == 1
    assert "広告表記" in result.rejected[0][1]
    assert load(tmp_path / "queue", result.imported[0])["meta"]["hub_id"] == "tool-b"


def test_global_sponsored_setting_requires_disclosure(tmp_path: Path) -> None:
    result = run_import(tmp_path, [hub_item()], Config(sponsored=True))
    assert "広告表記" in result.rejected[0][1]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("紹介 #PR", True),
        ("紹介 ＃ＰＲ", True),
        ("#広告 紹介", True),
        ("【PR】紹介", True),
        ("PR\n\n紹介", True),
        ("PR: 広告を含みます", True),
        ("紹介", False),
        ("#PRO 向け", False),
        ("#PR担当者 向け", False),
        ("PRを作成するツール", False),
        ("https://example.org/#PR", False),
    ],
)
def test_disclosure_detection(text: str, expected: bool) -> None:
    assert has_disclosure(text) is expected


def test_split_sponsored_thread_keeps_disclosure_on_every_post(tmp_path: Path) -> None:
    text = "公式の料金表を比較しました。" * 25
    result = run_import(tmp_path, [hub_item(text=text, hashtags=["PR"], has_affiliate=True)])
    posts = load(tmp_path / "queue", result.imported[0])["posts"]
    assert len(posts) > 1
    assert all(has_disclosure(post) for post in posts)
    assert all(weighted_length(post) <= 280 for post in posts)
    joined = "".join(post.removeprefix("#PR\n") for post in posts)
    assert joined.startswith(text)


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("文字列", "オブジェクト"),
        ({"text": "本文"}, "id または slug"),
        (hub_item(text=" "), "text または body"),
        (hub_item(has_affiliate="true"), "has_affiliate"),
        (hub_item(url="javascript:alert(1)"), "url"),
        (hub_item(source_urls=["ftp://example.org/a"]), "source_urls"),
        (hub_item(source_urls="https://example.org/a"), "source_urls"),
        (hub_item(hashtags=[1]), "hashtags"),
        (hub_item(scheduled_date="11/3"), "scheduled_date"),
    ],
)
def test_invalid_item_does_not_block_valid_ones(tmp_path: Path, raw: object, reason: str) -> None:
    result = run_import(tmp_path, [raw, hub_item(id="valid")])
    assert reason in result.rejected[0][1]
    assert len(result.imported) == 1


def test_other_channels_are_skipped(tmp_path: Path) -> None:
    result = run_import(
        tmp_path, [hub_item(channel="youtube_shorts"), hub_item(channel="X"), hub_item(id="b")]
    )
    assert result.other_channels == 1
    assert (len(result.imported), result.duplicates) == (1, 1)


def test_cli_import_approve_and_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)

    def no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("外部通信は禁止です")

    monkeypatch.setattr("urllib.request.urlopen", no_network)
    source = tmp_path / "sns_queue.json"
    source.write_text(json.dumps([hub_item()], ensure_ascii=False), encoding="utf-8")
    assert run_cli(monkeypatch, "ai-hub", "import", "--input", str(source)) == 0
    assert "取込: 1件" in capsys.readouterr().out
    assert run_cli(monkeypatch, "ai-hub", "import", "--input", str(source)) == 0
    assert "重複をスキップ: 1件" in capsys.readouterr().out
    draft_id = next((tmp_path / "queue").glob("*.json")).stem
    assert run_cli(monkeypatch, "publish", draft_id) == 1
    assert not (tmp_path / "outbox/x").exists()
    assert run_cli(monkeypatch, "notify", draft_id) == 0
    assert run_cli(monkeypatch, "queue", "approve", draft_id) == 0
    assert run_cli(monkeypatch, "publish", draft_id) == 0
    assert "intent/post" in (tmp_path / f"outbox/x/{draft_id}.md").read_text(encoding="utf-8")


def test_cli_reports_rejections_and_invalid_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "sns_queue.json"
    source.write_text(json.dumps([hub_item(is_pr=True)]), encoding="utf-8")
    assert run_cli(monkeypatch, "ai-hub", "import", "--input", str(source)) == 1
    captured = capsys.readouterr()
    assert "却下: 1件" in captured.out
    assert "'tool-a'" in captured.err
    for content, message in (("{", "JSON として"), ('{"drafts": []}', "JSON 配列")):
        source.write_text(content, encoding="utf-8")
        assert run_cli(monkeypatch, "ai-hub", "import", "--input", str(source)) == 1
        assert message in capsys.readouterr().err


def test_radar_weekly_from_local_feed() -> None:
    draft = make_radar_weekly(read_radar(str(FEED)), TODAY, 5, Config())
    posts = draft["posts"]
    assert draft["kind"] == "ai-radar"
    assert draft["status"] == "pending"
    # 週の境界は JST。UTC では同じ日でも翌週になる記事は含めない。
    assert draft["meta"]["article_guids"] == [
        "https://example.org/official/model",
        "https://example.org/official/agent",
    ]
    assert posts[0] == (
        "【AI週刊レーダー】2026-11-01までの7日間から、押さえておきたい2件。\n"
        "主な話題: llm・release・agent"
    )
    # 一次情報の URL は改変せず、本文の抜粋も載せない。
    assert posts[1] == (
        "新しいコード支援モデルの公開\n出所: 公式ブログ A\n"
        f"https://example.org/official/model?ref=feed\nひとこと:{PLACEHOLDER}"
    )
    assert "架空の要約" not in "".join(posts)
    query = parse_qs(urlsplit(posts[-1].split()[-1]).query)
    assert query == {
        "utm_source": ["x"],
        "utm_medium": ["social"],
        "utm_campaign": ["ai_radar_weekly"],
        "utm_content": ["2026-11-01"],
    }
    assert all(weighted_length(post) <= 280 for post in posts)
    assert len(make_radar_weekly(read_radar(str(FEED)), TODAY, 1, Config())["posts"]) == 3


def test_radar_http_feed_and_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("socket.getaddrinfo", resolve_to("93.184.215.14"))
    monkeypatch.setattr(
        "urllib.request.OpenerDirector.open",
        lambda self, url, timeout: io.BytesIO(FEED.read_bytes()),
    )
    articles = read_radar("https://example.org/feed.xml")
    assert len(articles) == 4
    with pytest.raises(ValueError, match="記事がありません"):
        make_radar_weekly(articles, date(2027, 1, 1), 5, Config())
    broken = tmp_path / "broken.xml"
    broken.write_text("<rss>", encoding="utf-8")
    with pytest.raises(ValueError, match="RSS として"):
        read_radar(str(broken))


def test_radar_config_and_existing_query(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[ai_radar]\nsite_url = "https://example.org/?lang=ja#top"\ncampaign = "custom"\n',
        encoding="utf-8",
    )
    config = load_config(path)
    assert with_utm(config.ai_radar_url, config, "w1") == (
        "https://example.org/?lang=ja&utm_source=x&utm_medium=social"
        "&utm_campaign=custom&utm_content=w1#top"
    )


def test_cli_radar_requires_human_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    command = ("ai-radar", "weekly", "--feed", str(FEED), "--week-end", "2026-11-01", "--top", "5")
    assert run_cli(monkeypatch, *command) == 0
    assert run_cli(monkeypatch, *command) == 1
    assert "既に存在" in capsys.readouterr().err
    queue = tmp_path / "queue"
    draft_id = next(queue.glob("ai-radar-*.json")).stem
    assert run_cli(monkeypatch, "queue", "approve", draft_id) == 1
    editor = tmp_path / "editor.py"
    editor.write_text(
        "import pathlib,sys\np=pathlib.Path(sys.argv[1])\n"
        f"p.write_text(p.read_text(encoding='utf-8').replace('{PLACEHOLDER}', '要確認'), encoding='utf-8')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EDITOR", f"{sys.executable} {editor}")
    edit(queue, draft_id)
    assert run_cli(monkeypatch, "queue", "approve", draft_id) == 0


def test_old_metrics_csv_is_unchanged_without_new_values(tmp_path: Path) -> None:
    path = tmp_path / "metrics.csv"
    path.write_text(f"{OLD_HEADER}\r\n2026-11-01,B,p1,300,200,,3,旧\r\n", encoding="utf-8")
    add(path, {"date": "2026-11-02", "plan": "B", "impressions": "300", "app_uu": "1"})
    assert path.read_text(encoding="utf-8").splitlines() == [
        OLD_HEADER,
        "2026-11-01,B,p1,300,200,,3,旧",
        "2026-11-02,B,,300,1,,,",
    ]
    result = judge(path, "B", TODAY, 30, date(2026, 11, 30), Config())
    assert result["result"] == "GO"
    assert "monetization" not in result


def test_old_metrics_csv_gains_columns_and_keeps_rows(tmp_path: Path) -> None:
    path = tmp_path / "metrics.csv"
    path.write_text(f'{OLD_HEADER}\r\n2026-11-01,B,p1,300,200,,3,"旧, メモ"\r\n', encoding="utf-8")
    add(
        path,
        {
            "date": "2026-11-02",
            "plan": "B",
            "impressions": "400",
            "link_clicks": "20",
            "conversions": "1",
        },
    )
    rows = read(path)
    assert path.read_text(encoding="utf-8").splitlines()[0] == (
        OLD_HEADER + ",link_clicks,conversions"
    )
    assert rows[0]["note"] == "旧, メモ"
    assert rows[0]["link_clicks"] == ""
    assert [child.name for child in tmp_path.iterdir()] == ["metrics.csv"]
    result = judge(path, "B", TODAY, 30, date(2026, 11, 30), Config())
    # クリック未記録の 300 表示は、クリック率の分母に含めない。
    assert result["monetization"] == {
        "link_clicks": 20,
        "conversions": 1,
        "click_through_rate": 0.05,
        "conversion_rate": 0.05,
    }
    assert (result["rows"], result["app_uu"], result["result"]) == (2, 200, "GO")


def test_zero_and_partial_monetization_values(tmp_path: Path) -> None:
    path = tmp_path / "metrics.csv"
    add(path, {"date": "2026-11-01", "plan": "B", "impressions": "0", "link_clicks": "0"})
    result = judge(path, "B", TODAY, 30, date(2026, 11, 30), Config())
    assert result["monetization"] == {
        "link_clicks": 0,
        "conversions": None,
        "click_through_rate": None,
        "conversion_rate": None,
    }


def test_cli_monetization_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    base = ("metrics", "add", "--plan", "B", "--date", "2026-11-01", "--impressions", "300")
    judging = ("metrics", "judge", "--plan", "B", "--start", "2026-11-01", "--today", "2026-11-30")
    assert run_cli(monkeypatch, *base, "--app-uu", "200") == 0
    assert run_cli(monkeypatch, *judging) == 0
    assert "収益化KPI" not in capsys.readouterr().out
    assert run_cli(monkeypatch, *base, "--link-clicks", "12", "--conversions", "3") == 0
    capsys.readouterr()
    assert run_cli(monkeypatch, *judging) == 0
    assert (
        "収益化KPI: リンククリック: 12、成約: 3、クリック率: 4.00%、成約率: 25.00%"
        in capsys.readouterr().out
    )
    assert run_cli(monkeypatch, *judging, "--json") == 0
    assert json.loads(capsys.readouterr().out)["monetization"]["conversions"] == 3
    assert run_cli(monkeypatch, *base, "--link-clicks", "-1") == 1


@pytest.mark.parametrize("flag", ["is_pr", "has_affiliate"])
def test_approval_blocks_disclosure_removed_by_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    queue = tmp_path / "queue"
    draft_id = run_import(tmp_path, [hub_item(hashtags=["PR"], **{flag: True})]).imported[0]
    edit_posts(tmp_path, monkeypatch, draft_id, "#PR", "#AI")
    with pytest.raises(ValueError, match="広告表記"):
        transition(queue, draft_id, "approved", allow_placeholder=True)
    assert load(queue, draft_id)["status"] == "pending"
    edit_posts(tmp_path, monkeypatch, draft_id, "#AI", "#PR")
    assert transition(queue, draft_id, "approved")["status"] == "approved"


def test_approval_checks_every_post_of_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "公式の料金表を比較しました。" * 25
    item = hub_item(text=text, hashtags=["PR"], is_pr=True)
    draft_id = run_import(tmp_path, [item]).imported[0]
    # 先頭の投稿だけ表記を消し、末尾のハッシュタグは残す。
    edit_posts(tmp_path, monkeypatch, draft_id, "#PR\\n公式", "公式")
    with pytest.raises(ValueError, match="1件目の投稿に"):
        transition(tmp_path / "queue", draft_id, "approved")


def test_approval_blocks_prohibited_phrase_added_by_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = tmp_path / "queue"
    draft_id = run_import(tmp_path, [hub_item()]).imported[0]
    edit_posts(tmp_path, monkeypatch, draft_id, "比較しました", "使ってみました")
    with pytest.raises(ValueError, match="禁止表現「使ってみた」"):
        transition(queue, draft_id, "approved")
    # 規約違反の下書きも却下はできる。
    assert transition(queue, draft_id, "rejected", "規約違反")["status"] == "rejected"


def test_radar_approval_blocks_prohibited_phrase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft = make_radar_weekly(read_radar(str(FEED)), TODAY, 5, Config())
    save_new(tmp_path / "queue", draft)
    edit_posts(tmp_path, monkeypatch, str(draft["id"]), PLACEHOLDER, "絶対に稼げる")
    with pytest.raises(ValueError, match="禁止表現「絶対稼げる」"):
        transition(tmp_path / "queue", str(draft["id"]), "approved")


def test_cli_approval_uses_sponsored_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    queue = tmp_path / "queue"
    draft_id = run_import(tmp_path, [hub_item()]).imported[0]
    cert = create_draft("cert", "2026-11-01", "q1", ["問題"], {"source": "cert-study"})
    save_new(queue, cert)
    (tmp_path / "config.toml").write_text("[display]\nsponsored = true\n", encoding="utf-8")
    assert run_cli(monkeypatch, "queue", "approve", draft_id) == 1
    assert "広告表記" in capsys.readouterr().err
    # 既存の cert / qa は先頭の投稿だけに表記を付ける仕様なので、対象にしない。
    assert run_cli(monkeypatch, "queue", "approve", str(cert["id"])) == 0


def test_sponsored_radar_can_be_approved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 長いタイトルを省略しても、表記の分を含めて上限に収まることも確かめる。
    articles = [replace(article, title="長" * 200) for article in read_radar(str(FEED))]
    draft = make_radar_weekly(articles, TODAY, 5, Config(sponsored=True))
    assert all(has_disclosure(post) for post in draft["posts"])
    assert all(weighted_length(post) <= 280 for post in draft["posts"])
    save_new(tmp_path / "queue", draft)
    edit_posts(tmp_path, monkeypatch, str(draft["id"]), PLACEHOLDER, "要確認")
    approved = transition(tmp_path / "queue", str(draft["id"]), "approved", sponsored=True)
    assert approved["status"] == "approved"


@pytest.mark.parametrize(
    "text",
    [
        "使ってみた",
        "使ってみました",
        "使って・みた",
        "使って…みました",
        "使ってみた。いい感じ",
        "使ってみたい人向けに使ってみた",
        "使ってみたくらいで",
        "絶対稼げる",
        "絶対に稼げる",
        "絶対に、稼げます",
        "実際に毎日使っています",
        "実際に毎日使ってます",
        "完全放置で",
        "買ってよかった",
        "買って良かった",
    ],
)
def test_prohibited_claims_are_detected(tmp_path: Path, text: str) -> None:
    assert find_prohibited(f"このツール、{text}。")
    assert "禁止表現" in run_import(tmp_path, [hub_item(text=text)]).rejected[0][1]


@pytest.mark.parametrize(
    "text",
    [
        "使ってみたい",
        "使ってみたいと思った",
        "使ってみたくなる機能",
        "使ってみたかった",
        "使ってみてください",
        "AIを使って、見た目を整える",
        "絶対に稼げない",
        "毎日使っていません",
    ],
)
def test_future_interest_and_neutral_text_are_allowed(tmp_path: Path, text: str) -> None:
    assert find_prohibited(text) == []
    assert len(run_import(tmp_path, [hub_item(text=text)]).imported) == 1


@pytest.mark.parametrize(
    "text",
    ["詳細 https://example.org/page#PR", "詳細#PR", "詳細 HTTPS://example.org/page#PR"],
)
def test_pr_tag_is_appended_when_not_visible(tmp_path: Path, text: str) -> None:
    assert not has_disclosure(text)
    result = run_import(tmp_path, [hub_item(text=text, url=None, hashtags=["PR"], is_pr=True)])
    posts = load(tmp_path / "queue", result.imported[0])["posts"]
    assert posts == [f"{text}\n#PR"]
    assert transition(tmp_path / "queue", result.imported[0], "approved")["status"] == "approved"


@pytest.mark.parametrize("text", ["紹介 #pr", "紹介 ＃ＰＲ"])
def test_visible_pr_tag_is_not_repeated(tmp_path: Path, text: str) -> None:
    result = run_import(tmp_path, [hub_item(text=text, url=None, hashtags=["PR"], is_pr=True)])
    assert load(tmp_path / "queue", result.imported[0])["posts"] == [text]


def test_crlf_disclosure_is_accepted(tmp_path: Path) -> None:
    assert has_disclosure("PR\r\n本文")
    assert has_disclosure("本文\rPR\r続き")
    result = run_import(
        tmp_path, [hub_item(text="PR\r\n本文", url=None, hashtags=None, is_pr=True)]
    )
    assert load(tmp_path / "queue", result.imported[0])["posts"] == ["PR\n本文"]


BAD_URLS = [
    "http://?foo",
    "https://",
    "https://:443/",
    "https://./",
    "https://example.org:port/",
    "https://[::1/",
    "https://user:pass@example.org/",
    "https://user@example.org/",
    "https://@example.org/",
    "https://example.org\\@example.net/",
    "javascript:alert(1)",
    "data:text/html,x",
    "file:///etc/passwd",
    "//example.org/a",
    "https://example.org/a\nb",
    "https://example.org/\x00",
    "https://example.org/\u200b",
]


@pytest.mark.parametrize("url", BAD_URLS)
def test_unsafe_urls_are_rejected_everywhere(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], url: str
) -> None:
    result = run_import(
        tmp_path, [hub_item(url=url), hub_item(id="b", source_urls=[url]), hub_item(id="c")]
    )
    assert [reason.split()[0] for _, reason in result.rejected] == ["url", "source_urls"]
    assert len(result.imported) == 1
    with pytest.raises(ValueError, match="ai_radar.site_url"):
        with_utm(url, Config(), "w1")
    if url.isprintable():
        feed = tmp_path / "feed.xml"
        original = "https://example.org/official/model?ref=feed"
        content = FEED.read_text(encoding="utf-8")
        assert original in content
        feed.write_text(content.replace(original, url), encoding="utf-8")
        assert len(read_radar(str(feed))) == 3
        captured = capsys.readouterr().err
        assert "記事を除外" in captured
        assert url not in captured


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org",
        "https://example.org:8443/a?b=c#d",
        "https://例え.jp/パス",
        "https://[2606:4700::1111]/",
    ],
)
def test_valid_urls_are_kept(url: str) -> None:
    assert feeds.check_url(url, "url") == url


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
@pytest.mark.parametrize("dtd", ["<!DOCTYPE rss>", '<!DOCTYPE rss [<!ENTITY a "x">]>'])
def test_feed_with_dtd_is_rejected(tmp_path: Path, encoding: str, dtd: str) -> None:
    feed = tmp_path / "feed.xml"
    xml = f'<?xml version="1.0" encoding="{encoding}"?>{dtd}<rss><channel/></rss>'
    feed.write_bytes(xml.encode(encoding))
    with pytest.raises(ValueError, match="DTD"):
        read_radar(str(feed))


def test_doctype_inside_cdata_is_not_a_dtd(tmp_path: Path) -> None:
    feed = tmp_path / "feed.xml"
    feed.write_text(
        "<rss><channel><title><![CDATA[<!DOCTYPE html>]]></title></channel></rss>",
        encoding="utf-8",
    )
    assert read_radar(str(feed)) == []


def test_oversized_feed_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    content = FEED.read_bytes()
    monkeypatch.setattr(feeds, "MAX_FEED_BYTES", len(content))
    assert len(read_radar(str(FEED))) == 4
    feed = tmp_path / "feed.xml"
    feed.write_bytes(content + b"\n")
    with pytest.raises(ValueError, match="上限"):
        read_radar(str(feed))
    monkeypatch.setattr("socket.getaddrinfo", resolve_to("93.184.215.14"))
    monkeypatch.setattr(
        "urllib.request.OpenerDirector.open",
        lambda self, url, timeout: io.BytesIO(content + b"\n"),
    )
    with pytest.raises(ValueError, match="上限"):
        read_radar("https://example.org/feed.xml")


@pytest.mark.parametrize(
    "addresses",
    [
        ("127.0.0.1",),
        ("10.0.0.1",),
        ("192.168.1.1",),
        ("169.254.169.254",),
        ("100.64.0.1",),
        ("0.0.0.0",),
        ("224.0.0.1",),
        ("::1",),
        ("fe80::1%lo0",),
        ("fc00::1",),
        ("::ffff:127.0.0.1",),
        ("2002:7f00:1::",),
        ("93.184.215.14", "127.0.0.1"),
    ],
)
def test_internal_feed_hosts_are_rejected(
    monkeypatch: pytest.MonkeyPatch, addresses: tuple[str, ...]
) -> None:
    def no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("接続してはいけません")

    monkeypatch.setattr("socket.getaddrinfo", resolve_to(*addresses))
    monkeypatch.setattr("urllib.request.OpenerDirector.open", no_network)
    with pytest.raises(ValueError, match="内部ネットワーク"):
        read_radar("https://example.org/feed.xml")


@pytest.fixture
def redirect_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """パスの続きを転送先として返すサーバー。テスト中だけ 127.0.0.1 を公開扱いにする。"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            target = self.path.removeprefix("/to/")
            if target == self.path:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(FEED.read_bytes())
                return
            self.send_response(302)
            self.send_header("Location", target)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    is_public = feeds._is_public
    monkeypatch.setattr(feeds, "_is_public", lambda ip: ip == "127.0.0.1" or is_public(ip))
    monkeypatch.setenv("no_proxy", "*")
    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    thread.join()


def test_feed_redirects_are_checked(redirect_server: str) -> None:
    assert len(read_radar(f"{redirect_server}/to/{redirect_server}/feed.xml")) == 4
    with pytest.raises(ValueError, match="内部ネットワーク"):
        read_radar(f"{redirect_server}/to/http://169.254.169.254/latest")
    with pytest.raises(ValueError, match="フィードの接続先"):
        read_radar(f"{redirect_server}/to/ftp://example.org/feed.xml")
    with pytest.raises(OSError, match="not allowed"):
        read_radar(f"{redirect_server}/to/file:///etc/passwd")


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"url": False}, "url"),
        ({"url": 0}, "url"),
        ({"source_urls": False}, "source_urls"),
        ({"source_urls": ""}, "source_urls"),
        ({"text": False, "body": "本文"}, "text"),
        ({"text": None, "body": 1}, "body"),
        ({"channel": ""}, "channel"),
        ({"channel": " "}, "channel"),
        ({"channel": False}, "channel"),
        ({"channel": ["x"]}, "channel"),
    ],
)
def test_wrong_types_are_rejected(
    tmp_path: Path, overrides: dict[str, object], reason: str
) -> None:
    result = run_import(tmp_path, [hub_item(**overrides)])
    assert result.other_channels == 0
    assert result.rejected[0][1].startswith(reason)


def test_blank_text_falls_back_to_body(tmp_path: Path) -> None:
    result = run_import(tmp_path, [hub_item(text=" \n", body="本文", url="", hashtags=None)])
    assert load(tmp_path / "queue", result.imported[0])["posts"] == ["本文"]


def test_save_failure_does_not_stop_import(tmp_path: Path) -> None:
    queue = tmp_path / "queue"
    # 保存できない文字を含む項目は、壊れたファイルを残さずに却下する。
    result = run_import(tmp_path, [hub_item(id="broken", text="本文\ud800"), hub_item(id="valid")])
    assert "'broken'" in result.rejected[0][0]
    assert [draft["meta"]["hub_id"] for draft in list_drafts(queue)] == ["valid"]
    assert len(list(queue.iterdir())) == 1


def test_existing_utm_parameters_are_replaced() -> None:
    url = "https://example.org/?utm_source=old&lang=ja&utm_source=older&utm_term=keep"
    assert parse_qs(urlsplit(with_utm(url, Config(), "w1")).query) == {
        "lang": ["ja"],
        "utm_term": ["keep"],
        "utm_source": ["x"],
        "utm_medium": ["social"],
        "utm_campaign": ["ai_radar_weekly"],
        "utm_content": ["w1"],
    }


def test_header_extension_keeps_original_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "metrics.csv"
    original = f"{OLD_HEADER}\r\n2026-11-01,B,p1,300,200,,3,旧\r\n"
    path.write_text(original, encoding="utf-8", newline="")
    path.chmod(0o644)
    row = {"date": "2026-11-02", "plan": "B", "impressions": "1", "link_clicks": "1"}

    def fail(*args: object) -> None:
        raise OSError("置換に失敗")

    with monkeypatch.context() as patch:
        patch.setattr("os.replace", fail)
        with pytest.raises(OSError, match="置換に失敗"):
            add(path, row)
    assert path.read_bytes().decode() == original
    assert [child.name for child in tmp_path.iterdir()] == ["metrics.csv"]
    add(path, row)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert [child.name for child in tmp_path.iterdir()] == ["metrics.csv"]
