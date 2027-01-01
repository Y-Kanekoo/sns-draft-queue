"""承認ゲートを迂回できないことの回帰テスト。"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import cast

import pytest

from sns_draft_queue.ai_hub import import_items
from sns_draft_queue.cert import make_daily
from sns_draft_queue.cli import main
from sns_draft_queue.config import Config, load_config
from sns_draft_queue.notify import notify
from sns_draft_queue.publish import publish
from sns_draft_queue.queue import (
    PLACEHOLDER,
    Draft,
    approval_digest,
    create_draft,
    edit,
    import_drafts,
    load,
    save,
    save_new,
    transition,
    validate_draft_id,
    verify_approval,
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


def write_artifact(source: Path, draft: Draft, name: str) -> None:
    source.mkdir(parents=True, exist_ok=True)
    (source / f"{name}.json").write_text(json.dumps(draft), encoding="utf-8")


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"status": "approved"}, "pending の下書きだけ"),
        ({"id": "other"}, "IDとファイル名が一致しません"),
        ({"kind": None}, "kind"),
        ({"kind": ""}, "kind"),
        ({"kind": " "}, "kind"),
        ({"kind": ["cert"]}, "kind"),
        ({"meta": None}, "meta"),
        ({"meta": []}, "meta"),
        ({"meta": "x"}, "meta"),
        ({"posts": []}, "投稿が空"),
        ({"posts": [" "]}, "投稿が空"),
        ({"posts": ["あ" * 141]}, "280字"),
        ({"posts": "x"}, "投稿データが不正"),
        ({"answer_posts": []}, "投稿が空"),
        ({"answer_posts": None}, "解答投稿データが不正"),
        ({"posts": ["\ud800"]}, "保存できない文字"),
    ],
)
def test_import_is_all_or_nothing(tmp_path: Path, changes: dict[str, object], reason: str) -> None:
    """不正な1件がファイル名順で最後にあっても、先の正しい下書きを取り込まない。"""
    queue, source = tmp_path / "queue", tmp_path / "artifact"
    save_new(source, create_draft("cert", "2026-11-01", "x", ["問題"], {}))
    bad = create_draft("qa", "2026-11-01", "x", ["投稿"], {})
    write_artifact(source, {**bad, "id": "zzz", **changes}, "zzz")
    with pytest.raises(ValueError, match=reason) as error:
        import_drafts(queue, source)
    assert "zzz.json" in str(error.value)
    assert not queue.exists()


@pytest.mark.parametrize("content", ["{", "[]", "null", "[" * 200_000, "\udcff"])
def test_import_rejects_unreadable_json_before_saving(tmp_path: Path, content: str) -> None:
    queue, source = tmp_path / "queue", tmp_path / "artifact"
    save_new(source, create_draft("cert", "2026-11-01", "x", ["問題"], {}))
    (source / "zzz.json").write_bytes(content.encode("utf-8", "surrogateescape"))
    with pytest.raises(ValueError, match=r"zzz\.json"):
        import_drafts(queue, source)
    assert not queue.exists()


def test_import_rolls_back_when_saving_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue, source = tmp_path / "queue", tmp_path / "artifact"
    existing = create_draft("cert", "2026-11-01", "kept", ["既存"], {})
    save_new(queue, existing)
    for key in ("a", "b"):
        save_new(source, create_draft("qa", "2026-11-01", key, ["投稿"], {}))
    saved: list[Path] = []

    def failing_save(queue_dir: Path, draft: Draft) -> Path:
        if saved:
            raise OSError("空き容量がありません")
        saved.append(save_new(queue_dir, draft))
        return saved[0]

    monkeypatch.setattr("sns_draft_queue.queue.save_new", failing_save)
    with pytest.raises(OSError, match="空き容量"):
        import_drafts(queue, source)
    assert [path.stem for path in queue.iterdir()] == [existing["id"]]


def test_import_fills_missing_meta(tmp_path: Path) -> None:
    draft = create_draft("cert", "2026-11-01", "x", ["問題"], {})
    del draft["meta"]
    save_new(tmp_path / "artifact", draft)
    assert import_drafts(tmp_path / "queue", tmp_path / "artifact") == (1, 0)
    assert load(tmp_path / "queue", str(draft["id"]))["meta"] == {}


@pytest.mark.parametrize("meta", [None, [], "x"])
def test_malformed_meta_is_a_value_error_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, meta: object
) -> None:
    queue = tmp_path / "queue"
    draft = create_draft("ai-hub", "2026-11-01", "x", ["投稿"], {})
    draft["meta"] = meta
    save(queue, draft)
    monkeypatch.setenv("EDITOR", "false")  # エディタを開く前に拒否する。
    hub = tmp_path / "hub.json"
    hub.write_text("[]", encoding="utf-8")
    day = date(2026, 11, 1)
    for call in (
        lambda: approval_digest(draft),
        lambda: transition(queue, str(draft["id"]), "approved"),
        lambda: edit(queue, str(draft["id"])),
        lambda: make_daily(FIXTURES / "cert-study", "fe", day, queue, Config()),
        lambda: import_items(queue, hub, day, Config()),
    ):
        with pytest.raises(ValueError, match="meta は JSON オブジェクト"):
            call()


# --- 下書きID ---------------------------------------------------------------

BAD_IDS = [
    "",
    ".",
    "..",
    "../x",
    "/x",
    "a/b",
    "a/",
    "..\\x",
    "a\\b",
    "a\0",
    "a\nb",
    "a\x7f",
    None,
    1,
    ["a"],
]


@pytest.mark.parametrize("value", BAD_IDS)
def test_unsafe_draft_id_is_rejected_everywhere(tmp_path: Path, value: object) -> None:
    queue = tmp_path / "queue"
    draft = approved_hub(queue)
    before = sorted(tmp_path.rglob("*"))
    draft["id"] = value
    # ハッシュごと作り直しても、出力先の外へは書けない。
    last_record(draft)["content_sha256"] = approval_digest(draft)
    for call in (
        lambda: validate_draft_id(value),
        lambda: save(queue, draft),
        lambda: save_new(queue, draft),
        lambda: load(queue, cast(str, value)),
        lambda: verify_approval(draft),
        lambda: publish(draft, tmp_path / "out"),
        lambda: notify(draft, None, tmp_path / "out"),
    ):
        with pytest.raises(ValueError, match="不正な下書きID"):
            call()
    assert sorted(tmp_path.rglob("*")) == before


@pytest.mark.parametrize("name", ["a\\b", "a\nb"])
def test_import_rejects_unsafe_id_matching_file_name(tmp_path: Path, name: str) -> None:
    draft = create_draft("cert", "2026-11-01", "x", ["問題"], {})
    # 先に保存される正しい下書きがあっても、検証の段階で止まる。
    save_new(tmp_path / "artifact", {**draft, "id": "Z"})
    write_artifact(tmp_path / "artifact", {**draft, "id": name}, name)
    with pytest.raises(ValueError, match="不正な下書きID"):
        import_drafts(tmp_path / "queue", tmp_path / "artifact")
    assert not (tmp_path / "queue").exists()


@pytest.mark.parametrize("value", ["../escaped", "other", None])
def test_load_rejects_id_different_from_file_name(tmp_path: Path, value: object) -> None:
    draft = create_draft("cert", "2026-11-01", "x", ["問題"], {})
    write_artifact(tmp_path, {**draft, "id": value}, "x")
    with pytest.raises(ValueError, match="IDとファイル名が一致しません"):
        load(tmp_path, "x")


def test_dotted_ids_do_not_share_output_files(tmp_path: Path) -> None:
    queue = tmp_path / "queue"
    published: set[Path] = set()
    notified: set[Path] = set()
    for draft_id in ("v1.0", "v1.1"):
        draft = {**create_draft("cert", "2026-11-01", "x", [draft_id], {}), "id": draft_id}
        save_new(queue, draft)
        notified.update(notify(draft, None, tmp_path / "discord"))
        published.update(publish(transition(queue, draft_id, "approved"), tmp_path / "x"))
    assert {path.name for path in published} == {
        "v1.0.md",
        "v1.0.html",
        "v1.1.md",
        "v1.1.html",
    }
    assert len(notified) == 4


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


@pytest.mark.parametrize("post", [f"ひとこと:{PLACEHOLDER}", f"使ってみた {PLACEHOLDER} #PR"])
def test_no_placeholder_warning_when_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], post: str
) -> None:
    """規約違反で拒否するときは、承認・出力したと読める警告を出さない。"""
    queue = tmp_path / "queue"
    draft = create_draft("ai-hub", "2026-11-01", "x", [post], {"is_pr": True})
    save_new(queue, draft)
    with pytest.raises(ValueError, match="承認できません"):
        transition(queue, str(draft["id"]), "approved", allow_placeholder=True)
    forged = approved_hub(tmp_path / "other")
    forged["posts"] = [post]
    last_record(forged).update(allow_placeholder=True, content_sha256=approval_digest(forged))
    with pytest.raises(ValueError, match="承認できません"):
        publish(forged, tmp_path / "out")
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "changes",
    [
        {"posts": []},
        {"posts": ["  "]},
        {"posts": ["あ" * 141]},
        {"answer_posts": []},
        {"answer_posts": [""]},
        {"answer_posts": ["あ" * 141]},
    ],
)
def test_empty_or_too_long_posts_cannot_pass_the_gate(
    tmp_path: Path, changes: dict[str, object]
) -> None:
    queue = tmp_path / "queue"
    draft = create_draft("cert", "2026-11-01", "x", ["問題"], {})
    save(queue, {**draft, **changes})
    draft_id = str(draft["id"])
    with pytest.raises(ValueError, match="投稿が空|280字"):
        transition(queue, draft_id, "approved")
    assert load(queue, draft_id)["status"] == "pending"
    save(queue, draft)
    approved = {**transition(queue, draft_id, "approved"), **changes}
    last_record(approved)["content_sha256"] = approval_digest(approved)
    with pytest.raises(ValueError, match="投稿が空|280字"):
        publish(approved, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_save_keeps_existing_file_when_content_is_not_encodable(tmp_path: Path) -> None:
    draft = create_draft("cert", "2026-11-01", "x", ["問題"], {})
    save_new(tmp_path, draft)
    with pytest.raises(ValueError, match="保存できない文字"):
        transition(tmp_path, str(draft["id"]), "approved", note="\udcff")
    assert load(tmp_path, str(draft["id"])) == draft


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


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None])
def test_sponsored_argument_must_be_boolean(tmp_path: Path, value: object) -> None:
    sponsored = cast(bool, value)
    queue = tmp_path / "queue"
    draft = create_draft("cert", "2026-11-01", "x", ["問題"], {})
    save_new(queue, draft)
    draft_id = str(draft["id"])
    for action in ("approved", "rejected"):
        with pytest.raises(ValueError, match="sponsored"):
            transition(queue, draft_id, action, note="理由", sponsored=sponsored)
    assert load(queue, draft_id)["status"] == "pending"
    approved = transition(queue, draft_id, "approved")
    with pytest.raises(ValueError, match="sponsored"):
        verify_approval(approved, sponsored)
    with pytest.raises(ValueError, match="sponsored"):
        publish(approved, tmp_path / "out", sponsored)
    assert not (tmp_path / "out").exists()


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
