"""JSON キューと承認状態。"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

from .compliance import check_approval, check_sponsored
from .xtext import validate_posts

JST = ZoneInfo("Asia/Tokyo")
Draft = dict[str, object]
PLACEHOLDER = "（ここに自分の見解を書く）"
REAPPROVE = "status を pending に戻し、内容を確認して queue approve で承認し直してください"


def now() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


def validate_draft_id(value: object) -> str:
    """ID をファイル名として使う前に、ディレクトリの外を指さないことを確かめる。"""
    if (
        not isinstance(value, str)
        or value in {"", ".", ".."}
        or Path(value).name != value
        or "/" in value
        or "\\" in value
        or not value.isprintable()
    ):
        raise ValueError("不正な下書きIDです")
    return value


def create_id(kind: str, date: str, key: str) -> str:
    digest = hashlib.sha256(key.encode()).hexdigest()[:10]
    return f"{kind}-{date}-{digest}"


def create_draft(
    kind: str,
    date: str,
    key: str,
    posts: list[str],
    meta: Draft,
    answer_posts: list[str] | None = None,
) -> Draft:
    validate_posts(posts)
    if answer_posts is not None:
        validate_posts(answer_posts)
    draft_id = create_id(kind, date, key)
    draft: Draft = {
        "id": draft_id,
        "kind": kind,
        "date": date,
        "status": "pending",
        "posts": posts,
        "meta": meta,
        "created_at": now(),
        "history": [{"at": now(), "action": "created", "note": ""}],
    }
    if answer_posts is not None:
        draft["answer_posts"] = answer_posts
    return draft


def encode_draft(draft: Draft) -> bytes:
    try:
        return (json.dumps(draft, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("下書きに UTF-8 で保存できない文字が含まれています") from None


def save(queue_dir: Path, draft: Draft) -> Path:
    draft_id = validate_draft_id(draft.get("id"))
    # 符号化できない文字で失敗しても、既存のファイルを壊さず、書きかけも残さない。
    content = encode_draft(draft)
    queue_dir.mkdir(parents=True, exist_ok=True)
    path = queue_dir / f"{draft_id}.json"
    path.write_bytes(content)
    return path


def save_new(queue_dir: Path, draft: Draft) -> Path:
    draft_id = validate_draft_id(draft.get("id"))
    content = encode_draft(draft)
    queue_dir.mkdir(parents=True, exist_ok=True)
    path = queue_dir / f"{draft_id}.json"
    try:
        with path.open("xb") as stream:
            stream.write(content)
    except FileExistsError:
        raise ValueError(f"同じ下書きが既に存在します: {draft_id}") from None
    return path


def read_draft(path: Path) -> Draft:
    try:
        draft = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError):
        raise ValueError(f"下書きを JSON として読み取れません: {path.name}") from None
    if not isinstance(draft, dict):
        raise ValueError(f"下書きは JSON オブジェクトにしてください: {path.name}")
    return cast(Draft, draft)


def load(queue_dir: Path, draft_id: str) -> Draft:
    validate_draft_id(draft_id)
    path = queue_dir / f"{draft_id}.json"
    if not path.is_file():
        raise ValueError(f"下書きが見つかりません: {draft_id}")
    draft = read_draft(path)
    if draft.get("id") != draft_id:
        raise ValueError(f"下書きIDとファイル名が一致しません: {path.name}")
    return draft


def list_drafts(queue_dir: Path, status: str | None = None, kind: str | None = None) -> list[Draft]:
    drafts = [read_draft(path) for path in sorted(queue_dir.glob("*.json"))]
    return [
        draft
        for draft in drafts
        if (status is None or draft.get("status") == status)
        and (kind is None or draft.get("kind") == kind)
    ]


def posts_of(draft: Draft) -> list[str]:
    posts = draft.get("posts")
    if not isinstance(posts, list) or not all(isinstance(post, str) for post in posts):
        raise ValueError("投稿データが不正です")
    return cast(list[str], posts)


def answer_posts_of(draft: Draft) -> list[str]:
    posts = draft.get("answer_posts", [])
    if not isinstance(posts, list) or not all(isinstance(post, str) for post in posts):
        raise ValueError("解答投稿データが不正です")
    return cast(list[str], posts)


def meta_of(draft: Draft) -> Draft:
    meta = draft.get("meta", {})
    if not isinstance(meta, dict):
        raise ValueError(f"meta は JSON オブジェクトにしてください: {draft.get('id')}")
    return cast(Draft, meta)


def validate_content(draft: Draft) -> None:
    """生成時と同じ条件で、空の投稿や長すぎる投稿を拒否する。"""
    validate_posts(posts_of(draft))
    if "answer_posts" in draft:
        validate_posts(answer_posts_of(draft))


def has_placeholder(draft: Draft) -> bool:
    return any(
        PLACEHOLDER in post for post in posts_of(draft) + answer_posts_of(draft)
    ) or PLACEHOLDER in str(meta_of(draft).get("note_markdown", ""))


def approval_digest(draft: Draft) -> str:
    """承認の対象（文面と、検査の要否を決める種別・メタ情報）の SHA-256 を返す。"""
    target = {
        "id": draft.get("id"),
        "kind": draft.get("kind"),
        "meta": meta_of(draft),
        "posts": posts_of(draft),
        "answer_posts": answer_posts_of(draft),
    }
    return hashlib.sha256(json.dumps(target, sort_keys=True).encode()).hexdigest()


def verify_approval(draft: Draft, sponsored: bool = False) -> None:
    """承認記録と現在の内容を突き合わせ、承認時と同じ検査をやり直す。

    状態の文字列だけでは、JSON の直接編集と正規の承認を区別できないため。
    """
    check_sponsored(sponsored)
    if draft.get("status") != "approved":
        raise ValueError("承認済みの下書きだけを公開用に出力できます")
    history = draft.get("history")
    record = history[-1] if isinstance(history, list) and history else None
    if not isinstance(record, dict) or record.get("action") != "approved":
        raise ValueError(f"承認記録がありません。{REAPPROVE}")
    try:
        valid = datetime.fromisoformat(record["at"]).tzinfo is not None
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid or not isinstance(record.get("note"), str):
        raise ValueError(f"承認記録の日時またはメモが不正です。{REAPPROVE}")
    if "content_sha256" not in record:
        raise ValueError(f"承認記録に内容のハッシュがありません。{REAPPROVE}")
    if record["content_sha256"] != approval_digest(draft):
        raise ValueError(f"承認後に内容が変更されています。{REAPPROVE}")
    validate_draft_id(draft.get("id"))
    validate_content(draft)
    placeholder = has_placeholder(draft)
    if placeholder and record.get("allow_placeholder") is not True:
        raise ValueError(f"見解のプレースホルダが残っています。{REAPPROVE}")
    check_approval(
        draft.get("kind"), meta_of(draft), posts_of(draft) + answer_posts_of(draft), sponsored
    )
    # 検査で拒否する場合に、出力したと誤解させる警告を出さない。
    if placeholder:
        print("警告: 見解のプレースホルダを残して出力します", file=sys.stderr)


def read_import(path: Path) -> Draft:
    """取込元の1件を検証し、保存できる形で返す。"""
    draft = read_draft(path)
    if draft.get("id") != path.stem:
        raise ValueError(f"下書きIDとファイル名が一致しません: {path.name}")
    if draft.get("status") != "pending":
        raise ValueError(f"取り込めるのは pending の下書きだけです: {path.name}")
    try:
        validate_draft_id(draft["id"])
        kind = draft.get("kind")
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("kind は空でない文字列にしてください")
        draft["meta"] = meta_of(draft)
        validate_content(draft)
        # 取込元の履歴は検証できないため引き継がず、取り込みの記録から始める。
        draft["history"] = [{"at": now(), "action": "imported", "note": ""}]
        encode_draft(draft)
    except ValueError as error:
        raise ValueError(f"取り込めない下書きです: {path.name}: {error}") from None
    return draft


def import_drafts(queue_dir: Path, source_dir: Path) -> tuple[int, int]:
    """pending の下書きだけを取り込む。承認は必ずこのキューで行う。

    1件でも不正なら何も取り込まないよう、全件を検証してから保存する。
    """
    if not source_dir.is_dir():
        raise ValueError(f"取込元ディレクトリが見つかりません: {source_dir}")
    drafts = [read_import(path) for path in sorted(source_dir.glob("*.json"))]
    new = [draft for draft in drafts if not (queue_dir / f"{draft['id']}.json").exists()]
    saved: list[Path] = []
    try:
        for draft in new:
            saved.append(save_new(queue_dir, draft))
    except (ValueError, OSError):
        # 容量不足などで保存が途中で止まった場合も、一部だけ取り込んだ状態を残さない。
        for path in saved:
            path.unlink(missing_ok=True)
        raise
    return len(new), len(drafts) - len(new)


def transition(
    queue_dir: Path,
    draft_id: str,
    action: str,
    note: str = "",
    allow_placeholder: bool = False,
    url: str = "",
    sponsored: bool = False,
) -> Draft:
    check_sponsored(sponsored)
    draft = load(queue_dir, draft_id)
    expected = "approved" if action == "posted" else "pending"
    if draft["status"] != expected:
        raise ValueError(f"{action} は {expected} の下書きだけに実行できます")
    record: Draft = {"at": now(), "action": action, "note": note}
    if action == "approved":
        validate_content(draft)
        placeholder = has_placeholder(draft)
        if placeholder and not allow_placeholder:
            raise ValueError(
                "見解のプレースホルダが残っています。編集するか --allow-placeholder を指定してください"
            )
        check_approval(
            draft.get("kind"), meta_of(draft), posts_of(draft) + answer_posts_of(draft), sponsored
        )
        # 検査で拒否する場合に、承認したと誤解させる警告を出さない。
        if placeholder:
            print("警告: 見解のプレースホルダを残して承認します", file=sys.stderr)
            record["allow_placeholder"] = True
        record["content_sha256"] = approval_digest(draft)
    if action == "posted":
        if not url.startswith("https://x.com/") and not url.startswith("https://twitter.com/"):
            raise ValueError("X の投稿URLを指定してください")
        draft["post_url"] = url
    if action == "rejected" and not note.strip():
        raise ValueError("却下理由を入力してください")
    if action not in {"approved", "rejected", "posted"}:
        raise ValueError("不正な操作です")
    draft["status"] = action
    history = cast(list[Draft], draft["history"])
    history.append(record)
    save(queue_dir, draft)
    return draft


def edit(queue_dir: Path, draft_id: str) -> Draft:
    draft = load(queue_dir, draft_id)
    if draft["status"] != "pending":
        raise ValueError("編集できるのは pending の下書きだけです")
    # エディタでの作業が無駄にならないよう、開く前に確かめる。
    meta = meta_of(draft)
    editor = os.environ.get("EDITOR", "vi")
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "posts.json"
        editable: object = (
            {"posts": posts_of(draft), "answer_posts": answer_posts_of(draft)}
            if "answer_posts" in draft
            else posts_of(draft)
        )
        path.write_text(json.dumps(editable, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        subprocess.run([*shlex.split(editor), str(path)], check=True)
        edited = json.loads(path.read_text(encoding="utf-8"))
    if "answer_posts" in draft:
        if not isinstance(edited, dict) or set(edited) != {"posts", "answer_posts"}:
            raise ValueError(
                "編集結果は posts と answer_posts を含むJSONオブジェクトにしてください"
            )
        candidate = cast(dict[str, object], edited)
        answers = candidate["answer_posts"]
        if not isinstance(answers, list) or not all(isinstance(post, str) for post in answers):
            raise ValueError("answer_posts は文字列のJSON配列にしてください")
        validate_posts(cast(list[str], answers))
        draft["answer_posts"] = answers
        edited = candidate["posts"]
    if not isinstance(edited, list) or not all(isinstance(post, str) for post in edited):
        raise ValueError("編集結果は文字列のJSON配列にしてください")
    posts = cast(list[str], edited)
    validate_posts(posts)
    draft["posts"] = posts
    if draft.get("kind") == "qa" and "note_markdown" in meta:
        meta["note_markdown"] = "# QA週刊ダイジェスト\n\n" + "\n\n".join(posts[1:]) + "\n"
    cast(list[Draft], draft["history"]).append({"at": now(), "action": "edited", "note": ""})
    save(queue_dir, draft)
    return draft
