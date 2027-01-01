"""queue list の絞り込みと、表示の無害化の回帰テスト。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from sns_draft_queue.cli import main
from sns_draft_queue.queue import create_draft, load, save_new


def run_cli(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["sns-queue", *args])
    return main()


def put(queue: Path, kind: str, key: str, meta: object) -> str:
    draft = create_draft(kind, "2026-11-01", key, ["投稿"], {})
    draft["meta"] = meta
    save_new(queue, draft)
    return str(draft["id"])


def test_list_filters_by_kind_and_shows_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    queue = tmp_path / "queue"
    lines = {
        "ai-hub": f"{put(queue, 'ai-hub', 'a', {'hub_id': 'tool-a'})}  pending  ai-hub  tool-a",
        "ai-radar": f"{put(queue, 'ai-radar', 'a', {})}  pending  ai-radar",
        "cert": f"{put(queue, 'cert', 'a', {'question_id': 'fe-a-1'})}  pending  cert  fe-a-1",
        "qa": f"{put(queue, 'qa', 'a', {})}  pending  qa",
    }
    assert run_cli(monkeypatch, "queue", "list") == 0
    assert capsys.readouterr().out.splitlines() == list(lines.values())
    for kind, line in lines.items():
        assert run_cli(monkeypatch, "queue", "list", "--status", "pending", "--kind", kind) == 0
        assert capsys.readouterr().out.splitlines() == [line]
        assert run_cli(monkeypatch, "queue", "list", "--status", "posted", "--kind", kind) == 0
        assert capsys.readouterr().out == ""
    with pytest.raises(SystemExit) as error:
        run_cli(monkeypatch, "queue", "list", "--kind", "unknown")
    assert error.value.code == 2


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (
            "evil\nai-hub-2027-01-02-0000000000  approved  ai-hub",
            "evil\\nai-hub-2027-01-02-0000000000  approved  ai-hub",
        ),
        ("a\rb\tc", "a\\rb\\tc"),
        ("\x1b[31mred\x1b[0m", "\\x1b[31mred\\x1b[0m"),
        ("a\u202eb\u2028c\u2029d\u0085e", "a\\u202eb\\u2028c\\u2029d\\x85e"),
        ("日本語 ID", "日本語 ID"),
        ("x" * 60, "x" * 60),
        ("x" * 500, "x" * 59 + "…"),
        ("\n" * 2 + "x" + "\n" * 2, "x"),
    ],
)
def test_list_label_is_sanitized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str,
    shown: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    draft_id = put(tmp_path / "queue", "ai-hub", "a", {"hub_id": value})
    assert run_cli(monkeypatch, "queue", "list") == 0
    assert capsys.readouterr().out == f"{draft_id}  pending  ai-hub  {shown}\n"


def test_imported_kind_cannot_forge_approved_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """queue import は任意の kind を受け入れるため、表示側で1件1行を守る。"""
    monkeypatch.chdir(tmp_path)
    draft_id = put(tmp_path / "artifact", "cert", "a", {})
    path = tmp_path / f"artifact/{draft_id}.json"
    draft = json.loads(path.read_text(encoding="utf-8"))
    draft["kind"] = "cert\ncert-x  approved  cert"
    path.write_text(json.dumps(draft), encoding="utf-8")
    assert run_cli(monkeypatch, "queue", "import", "artifact") == 0
    capsys.readouterr()
    assert run_cli(monkeypatch, "queue", "list") == 0
    expected = f"{draft_id}  pending  cert\\ncert-x  approved  cert\n"
    assert capsys.readouterr().out == expected
    assert load(tmp_path / "queue", draft_id)["status"] == "pending"


@pytest.mark.parametrize("column", ["id", "status", "kind"])
def test_list_columns_are_sanitized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    column: str,
) -> None:
    """queue/ を直接書き換えたファイルでも、どの列からも行を増やせない。"""
    monkeypatch.chdir(tmp_path)
    draft_id = put(tmp_path / "queue", "cert", "a", {})
    path = tmp_path / f"queue/{draft_id}.json"
    draft = json.loads(path.read_text(encoding="utf-8"))
    draft[column] = "a\r\n\x1b[2K\u202eb"
    path.write_text(json.dumps(draft), encoding="utf-8")
    assert run_cli(monkeypatch, "queue", "list") == 0
    columns = {"id": draft_id, "status": "pending", "kind": "cert"}
    columns[column] = "a\\r\\n\\x1b[2K\\u202eb"
    assert capsys.readouterr().out == "  ".join(columns.values()) + "\n"


def test_long_id_is_listed_in_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """一覧の ID は queue show などへそのまま渡せる。"""
    monkeypatch.chdir(tmp_path)
    draft = create_draft("cert", "2026-11-01", "a", ["投稿"], {})
    draft["id"] = "cert-" + "x" * 100
    save_new(tmp_path / "queue", draft)
    assert run_cli(monkeypatch, "queue", "list") == 0
    assert capsys.readouterr().out.split("  ")[0] == draft["id"]


def test_list_survives_malformed_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    queue = tmp_path / "queue"
    broken: list[object] = [[], None, 1, "x", {"hub_id": 123}, {"hub_id": " \n"}, {"hub_id": None}]
    expected = {
        f"{put(queue, 'ai-hub', f'broken-{index}', meta)}  pending  ai-hub"
        for index, meta in enumerate(broken)
    }
    expected.add(f"{put(queue, 'ai-hub', 'ok', {'hub_id': 'tool-a'})}  pending  ai-hub  tool-a")
    assert run_cli(monkeypatch, "queue", "list", "--kind", "ai-hub") == 0
    assert set(capsys.readouterr().out.splitlines()) == expected
