"""承認ゲートを迂回できないことの回帰テスト。"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from sns_draft_queue.cli import main
from sns_draft_queue.config import Config, load_config
from sns_draft_queue.publish import publish
from sns_draft_queue.queue import (
    PLACEHOLDER,
    Draft,
    approval_digest,
    create_draft,
    import_drafts,
    load,
    save,
    save_new,
    transition,
)

FIXTURES = Path(__file__).parent / "fixtures"
FORGED_APPROVAL = {"at": "2026-11-01T09:00:00+09:00", "action": "approved", "note": "確認済み"}
SPONSORED_TOML = "[display]\nsponsored = true\n"


def run_cli(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["sns-queue", *args])
    return main()


def approved_hub(queue: Path, text: str = "料金を比較しました。 #PR", is_pr: bool = True) -> Draft:
    draft = create_draft("ai-hub", "2026-11-01", "tool-a", [text], {"is_pr": is_pr})
    save_new(queue, draft)
    return transition(queue, str(draft["id"]), "approved")


def last_record(draft: Draft) -> Draft:
    return cast(list[Draft], draft["history"])[-1]


# --- queue import -----------------------------------------------------------


@pytest.mark.parametrize(
    "status", ["approved", "posted", "rejected", "Pending", "", None, ["pending"]]
)
def test_import_accepts_only_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: object,
) -> None:
    monkeypatch.chdir(tmp_path)
    draft = create_draft("cert", "2026-11-01", "x", ["問題"], {}, ["解答"])
    draft["status"] = status
    draft["history"] = [FORGED_APPROVAL]
    save_new(tmp_path / "artifact", draft)
    assert run_cli(monkeypatch, "queue", "import", "artifact") == 1
    assert "pending の下書きだけ" in capsys.readouterr().err
    assert not (tmp_path / "queue").exists()


def test_import_rejects_missing_status(tmp_path: Path) -> None:
    draft = create_draft("cert", "2026-11-01", "x", ["問題"], {})
    del draft["status"]
    save_new(tmp_path / "artifact", draft)
    with pytest.raises(ValueError, match="pending の下書きだけ"):
        import_drafts(tmp_path / "queue", tmp_path / "artifact")


def test_import_discards_forged_history(tmp_path: Path) -> None:
    queue = tmp_path / "queue"
    draft = create_draft("cert", "2026-11-01", "x", ["問題"], {})
    draft["history"] = [{**FORGED_APPROVAL, "content_sha256": approval_digest(draft)}]
    save_new(tmp_path / "artifact", draft)
    assert import_drafts(queue, tmp_path / "artifact") == (1, 0)
    imported = load(queue, str(draft["id"]))
    assert [record["action"] for record in cast(list[Draft], imported["history"])] == ["imported"]
    # 取り込み後に状態だけを書き換えても、持ち込んだ承認記録は使えない。
    imported["status"] = "approved"
    with pytest.raises(ValueError, match="承認記録がありません"):
        publish(imported, tmp_path / "out")


# --- publish ----------------------------------------------------------------


@pytest.mark.parametrize(
    "history",
    [
        None,
        [],
        "approved",
        ["approved"],
        [{"at": "2026-11-01T09:00:00+09:00", "action": "created", "note": ""}],
        [FORGED_APPROVAL, {**FORGED_APPROVAL, "action": "edited"}],
    ],
)
def test_cli_publish_rejects_status_without_approval_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    history: object,
) -> None:
    monkeypatch.chdir(tmp_path)
    draft = create_draft("cert", "2026-11-01", "x", ["問題"], {})
    draft["status"] = "approved"
    draft["history"] = history
    if history is None:
        del draft["history"]
    save(tmp_path / "queue", draft)
    assert run_cli(monkeypatch, "publish", str(draft["id"])) == 1
    assert "承認記録がありません" in capsys.readouterr().err
    assert not (tmp_path / "outbox").exists()


@pytest.mark.parametrize(
    "broken",
    [
        {"at": None},
        {"at": ""},
        {"at": "昨日"},
        {"at": "2026-11-01T09:00:00"},
        {"note": None},
    ],
)
def test_publish_rejects_malformed_approval_record(
    tmp_path: Path, broken: dict[str, object]
) -> None:
    draft = approved_hub(tmp_path / "queue")
    last_record(draft).update(broken)
    with pytest.raises(ValueError, match="承認記録の日時またはメモが不正"):
        publish(draft, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_publish_rejects_approval_without_digest(tmp_path: Path) -> None:
    """ハッシュを残す前の版で承認した下書きは、承認し直すまで出力しない。"""
    queue = tmp_path / "queue"
    draft = approved_hub(queue)
    del last_record(draft)["content_sha256"]
    with pytest.raises(ValueError, match="ハッシュがありません.*承認し直してください"):
        publish(draft, tmp_path / "out")
    # README に書いた承認し直しの手順で復旧できる。
    draft["status"] = "pending"
    save(queue, draft)
    approved = transition(queue, str(draft["id"]), "approved")
    assert all(path.is_file() for path in publish(approved, tmp_path / "out"))


def replace_posts(draft: Draft) -> None:
    draft["posts"] = ["差し替えた文面 #PR"]


def add_answer(draft: Draft) -> None:
    draft["answer_posts"] = ["追加した投稿 #PR"]


def clear_ad_flag(draft: Draft) -> None:
    draft["meta"] = {"is_pr": False}


def change_kind(draft: Draft) -> None:
    draft["kind"] = "cert"


def escape_outbox(draft: Draft) -> None:
    draft["id"] = "../escaped"


@pytest.mark.parametrize(
    "tamper", [replace_posts, add_answer, clear_ad_flag, change_kind, escape_outbox]
)
def test_publish_rejects_changes_after_approval(
    tmp_path: Path, tamper: Callable[[Draft], None]
) -> None:
    draft = approved_hub(tmp_path / "queue")
    tamper(draft)
    with pytest.raises(ValueError, match="承認後に内容が変更"):
        publish(draft, tmp_path / "out")
    assert list(tmp_path.glob("**/*.html")) == []


@pytest.mark.parametrize(
    ("post", "reason"),
    [
        ("料金を比較しました。", "広告表記"),
        ("使ってみました。 #PR", "禁止表現「使ってみた」"),
        (f"ひとこと:{PLACEHOLDER} #PR", "プレースホルダ"),
    ],
)
def test_cli_publish_rechecks_content_even_if_digest_matches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    post: str,
    reason: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    draft = approved_hub(tmp_path / "queue")
    draft["posts"] = [post]
    last_record(draft)["content_sha256"] = approval_digest(draft)
    save(tmp_path / "queue", draft)
    assert run_cli(monkeypatch, "publish", str(draft["id"])) == 1
    assert reason in capsys.readouterr().err
    assert not (tmp_path / "outbox").exists()


def test_publish_checks_disclosure_on_every_post(tmp_path: Path) -> None:
    draft = approved_hub(tmp_path / "queue")
    draft["posts"] = ["1件目 #PR", "2件目"]
    last_record(draft)["content_sha256"] = approval_digest(draft)
    with pytest.raises(ValueError, match="2件目の投稿に"):
        publish(draft, tmp_path / "out")


def test_explicit_placeholder_approval_can_be_published(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--allow-placeholder で承認した記録があるときだけ、プレースホルダを残して出力できる。"""
    queue = tmp_path / "queue"
    draft = create_draft("qa", "2026-11-01", "x", [f"ひとこと:{PLACEHOLDER}"], {})
    save_new(queue, draft)
    approved = transition(queue, str(draft["id"]), "approved", allow_placeholder=True)
    capsys.readouterr()
    publish(approved, tmp_path / "out")
    assert "警告" in capsys.readouterr().err


def test_allow_placeholder_is_recorded_only_when_needed(tmp_path: Path) -> None:
    draft = create_draft("qa", "2026-11-01", "x", ["見解あり"], {})
    save_new(tmp_path, draft)
    approved = transition(tmp_path, str(draft["id"]), "approved", allow_placeholder=True)
    assert "allow_placeholder" not in last_record(approved)


# --- 広告設定 ---------------------------------------------------------------


def test_cli_publish_uses_sponsored_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """承認後に広告案件へ切り替えた場合も、表記のない下書きを出力しない。"""
    monkeypatch.chdir(tmp_path)
    queue = tmp_path / "queue"
    draft = approved_hub(queue, "料金を比較しました。", is_pr=False)
    cert = create_draft("cert", "2026-11-01", "q1", ["問題"], {})
    save_new(queue, cert)
    transition(queue, str(cert["id"]), "approved")
    (tmp_path / "ads.toml").write_text(SPONSORED_TOML, encoding="utf-8")
    assert run_cli(monkeypatch, "--config", "ads.toml", "publish", str(draft["id"])) == 1
    assert "広告表記" in capsys.readouterr().err
    assert not (tmp_path / "outbox").exists()
    # cert / qa は先頭の投稿だけに表記を付ける仕様なので、承認時と同じく対象にしない。
    assert run_cli(monkeypatch, "--config", "ads.toml", "publish", str(cert["id"])) == 0
    assert run_cli(monkeypatch, "publish", str(draft["id"])) == 0


def test_cli_rejects_missing_explicit_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """設定ファイル名の打ち間違いで、広告設定が既定の false に落ちるのを防ぐ。"""
    monkeypatch.chdir(tmp_path)
    draft = approved_hub(tmp_path / "queue", "料金を比較しました。", is_pr=False)
    assert run_cli(monkeypatch, "--config", "typo.toml", "publish", str(draft["id"])) == 1
    assert "設定ファイルが見つかりません" in capsys.readouterr().err
    assert not (tmp_path / "outbox").exists()


def test_default_config_remains_optional(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert load_config() == Config()


@pytest.mark.parametrize("value", ['"false"', '"true"', "0", "1", "[]"])
def test_sponsored_must_be_boolean(tmp_path: Path, value: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f"[display]\nsponsored = {value}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="sponsored"):
        load_config(path)


@pytest.mark.parametrize("name", ["config.toml", "./config.toml"])
def test_cli_rejects_missing_config_named_like_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    """既定と同じ名前でも、明示した以上は不在を許さない。"""
    monkeypatch.chdir(tmp_path)
    assert run_cli(monkeypatch, "--config", name, "queue", "list") == 1
    assert "設定ファイルが見つかりません: config.toml" in capsys.readouterr().err
    assert run_cli(monkeypatch, "queue", "list") == 0


@pytest.mark.parametrize("path", [None, Path("config.toml")])
def test_dangling_config_symlink_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: Path | None
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("config.toml").symlink_to("ads.toml")
    with pytest.raises(ValueError, match="設定ファイルが見つかりません"):
        load_config(path)
    Path("ads.toml").write_text(SPONSORED_TOML, encoding="utf-8")
    assert load_config(path).sponsored is True


@pytest.mark.parametrize(
    ("toml", "reason"),
    [
        *((f"{name} = 1", f"{name} はテーブル") for name in ("apps", "utm", "display", "qa")),
        *((f"{name} = 1", f"{name} はテーブル") for name in ("ai_radar", "metrics")),
        ("[[display]]\nsponsored = true", "display はテーブル"),
        ('[display]\nhashtags = ["#PR"]', "display.hashtags はテーブル"),
        ("sponsored = true", "未知のキーがあります: sponsored"),
        ("[dispaly]\nsponsored = true", "未知のキーがあります: dispaly"),
        ("[display]\nsponsered = true", "未知のキーがあります: display.sponsered"),
        ("[qa]\nsponsored = true", "未知のキーがあります: qa.sponsored"),
        ("[apps]\nsponsored = true", "未知のキーがあります: apps.sponsored"),
        ("[display.hashtags]\nsponsored = true", "display.hashtags.sponsored"),
        ("[apps]\nfe = 1", "apps.fe は文字列"),
        ("[display]\nai_label = 1", "display.ai_label は文字列"),
        ("[display.hashtags]\nfe = 1", "display.hashtags.fe は文字列の配列"),
        ('[display.hashtags]\nfe = "#PR"', "display.hashtags.fe は文字列の配列"),
        ("[display.hashtags]\nfe = [1]", "display.hashtags.fe は文字列の配列"),
        ('[metrics]\nb_app_uu = "200"', "metrics.b_app_uu は数値"),
        ("[metrics]\nb_app_uu = true", "metrics.b_app_uu は数値"),
    ],
)
def test_cli_rejects_malformed_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    toml: str,
    reason: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("config.toml").write_text(toml + "\n", encoding="utf-8")
    assert run_cli(monkeypatch, "queue", "list") == 1
    assert reason in capsys.readouterr().err


def test_example_config_matches_defaults() -> None:
    """同梱の設定例のキーが、未知のキーの検査で弾かれない。"""
    assert load_config(Path(__file__).parents[1] / "config.example.toml") == Config()


# --- 正規の流れ -------------------------------------------------------------


@pytest.mark.parametrize("sponsored", [False, True])
@pytest.mark.parametrize("kind", ["cert", "qa", "ai-hub", "ai-radar"])
def test_regular_flow_from_import_to_posted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, sponsored: bool
) -> None:
    """別環境で生成 → queue import → 見解を編集 → 承認 → 出力 → 投稿記録が通る。"""
    hub = tmp_path / "hub.json"
    hub.write_text(
        json.dumps([{"id": "tool-a", "text": "料金を比較しました。", "hashtags": ["#PR"]}]),
        encoding="utf-8",
    )
    generate = {
        "cert": ("cert", "daily", "--source", str(FIXTURES / "cert-study"), "--exam", "fe")
        + ("--date", "2026-11-01"),
        "qa": ("qa", "weekly", "--feed", str(FIXTURES / "qa-feed.xml"))
        + ("--week-end", "2026-11-01"),
        "ai-hub": ("ai-hub", "import", "--input", str(hub)),
        "ai-radar": ("ai-radar", "weekly", "--feed", str(FIXTURES / "ai-radar-feed.xml"))
        + ("--week-end", "2026-11-01"),
    }[kind]
    for name in ("runner", "local"):
        (tmp_path / name).mkdir()
        if sponsored:
            (tmp_path / name / "config.toml").write_text(SPONSORED_TOML, encoding="utf-8")
    monkeypatch.chdir(tmp_path / "runner")
    assert run_cli(monkeypatch, *generate) == 0

    monkeypatch.chdir(tmp_path / "local")
    assert run_cli(monkeypatch, "queue", "import", "../runner/queue") == 0
    draft_id = next(Path("queue").glob("*.json")).stem
    assert run_cli(monkeypatch, "publish", draft_id) == 1
    if kind in {"qa", "ai-radar"}:
        editor = tmp_path / "editor.py"
        editor.write_text(
            "import pathlib,sys\np=pathlib.Path(sys.argv[1])\n"
            f"p.write_text(p.read_text(encoding='utf-8').replace({PLACEHOLDER!r}, '要確認'), encoding='utf-8')\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("EDITOR", f"{sys.executable} {editor}")
        assert run_cli(monkeypatch, "queue", "edit", draft_id) == 0
    assert run_cli(monkeypatch, "queue", "approve", draft_id, "--note", "確認済み") == 0
    assert run_cli(monkeypatch, "publish", draft_id) == 0
    assert "intent/post" in Path(f"outbox/x/{draft_id}.html").read_text(encoding="utf-8")
    url = "https://x.com/example/status/1"
    assert run_cli(monkeypatch, "queue", "mark-posted", draft_id, "--url", url) == 0
    assert load(Path("queue"), draft_id)["status"] == "posted"
