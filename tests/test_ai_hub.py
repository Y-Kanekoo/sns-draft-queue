from __future__ import annotations

import io
import json
import sys
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from sns_draft_queue.ai_hub import (
    PROHIBITED_PHRASES,
    ImportResult,
    has_disclosure,
    import_items,
    make_radar_weekly,
    read_radar,
    with_utm,
)
from sns_draft_queue.cli import main
from sns_draft_queue.config import Config, load_config
from sns_draft_queue.metrics import add, judge, read
from sns_draft_queue.queue import PLACEHOLDER, edit, list_drafts, load, transition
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
    source.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return import_items(tmp_path / "queue", source, today, config or Config())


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
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda url, timeout: io.BytesIO(FEED.read_bytes())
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
