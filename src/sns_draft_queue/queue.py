"""JSON キューと承認状態。"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .compliance import (
    CTA_SLOTS,
    NOTE_CHANNELS,
    NOTE_KIND,
    check_approval,
    check_sponsored,
    note_link_reasons,
)
from .feeds import is_http_url
from .xtext import threads_length, validate_posts

JST = ZoneInfo("Asia/Tokyo")
Draft = dict[str, object]
PLACEHOLDER = "（ここに自分の見解を書く）"
NOTE_URL_PLACEHOLDER = "（ここにnote記事URLを貼る）"
PLACEHOLDERS = (PLACEHOLDER, NOTE_URL_PLACEHOLDER)
THREADS_CHAR_LIMIT = 500
REAPPROVE = "status を pending に戻し、内容を確認して queue approve で承認し直してください"
POST_URL_HOSTS = frozenset({"x.com", "twitter.com"})
POST_URL_PATH_RE = re.compile(
    r"^/(?:[A-Za-z0-9_]{1,15}|i|i/web)/status/[0-9]{1,20}(?:/(?:photo|video)/[1-4])?/?$"
)
THREADS_POST_URL_HOSTS = frozenset(
    {"threads.com", "www.threads.com", "threads.net", "www.threads.net"}
)
THREADS_POST_URL_PATH_RE = re.compile(r"^/@[A-Za-z0-9_.]{1,30}/post/[A-Za-z0-9_-]{1,64}/?$")
_LINK_UNSUPPORTED_ERRNOS = frozenset(
    err
    for name in ("EPERM", "EOPNOTSUPP", "ENOTSUP", "EXDEV", "ENOSYS")
    if (err := getattr(errno, name, None)) is not None
)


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


def validate_post_url(url: str) -> str:
    """mark-posted に記録する X 投稿 URL を厳密に検証する。"""
    if not is_http_url(url):
        raise ValueError("X の投稿URLを指定してください")
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.port is not None
        or parts.netloc.lower() not in POST_URL_HOSTS
        or not POST_URL_PATH_RE.fullmatch(parts.path)
    ):
        raise ValueError("X の投稿URLを指定してください")
    return url


def validate_threads_post_url(url: str) -> str:
    """mark-posted に記録する Threads 投稿 URL を厳密に検証する。"""
    if not is_http_url(url):
        raise ValueError("Threads の投稿URLを指定してください")
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.port is not None
        or parts.netloc.lower() not in THREADS_POST_URL_HOSTS
        or not THREADS_POST_URL_PATH_RE.fullmatch(parts.path)
    ):
        raise ValueError("Threads の投稿URLを指定してください")
    return url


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


def _write_temp(directory: Path, prefix: str, content: bytes) -> Path:
    """umask に従う権限で固有の一時ファイルを作成し、fsync まで完了したパスを返す。"""
    for _ in range(16):
        temporary = directory / f".{prefix}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        except FileExistsError:
            continue
        try:
            stream = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            temporary.unlink(missing_ok=True)
            raise
        try:
            with stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            return temporary
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    raise OSError("一時ファイルを作成できません")


def write_atomic(path: Path, content: bytes) -> Path:
    """シンボリックリンクを拒否し、既存権限を保ったまま原子的に書き込む。"""
    if path.is_symlink():
        raise ValueError(f"シンボリックリンクには書き込めません: {path.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = _write_temp(path.parent, path.name, content)
    try:
        if path.is_symlink():
            raise ValueError(f"シンボリックリンクには書き込めません: {path.name}")
        if path.exists():
            shutil.copymode(path, temporary)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return path


def save(queue_dir: Path, draft: Draft) -> Path:
    draft_id = validate_draft_id(draft.get("id"))
    # 符号化できない文字で失敗しても、既存のファイルを壊さず、書きかけも残さない。
    content = encode_draft(draft)
    path = queue_dir / f"{draft_id}.json"
    return write_atomic(path, content)


def save_new(queue_dir: Path, draft: Draft) -> Path:
    draft_id = validate_draft_id(draft.get("id"))
    content = encode_draft(draft)
    queue_dir.mkdir(parents=True, exist_ok=True)
    path = queue_dir / f"{draft_id}.json"
    if path.is_symlink():
        raise ValueError(f"シンボリックリンクには書き込めません: {path.name}")
    temporary = _write_temp(queue_dir, path.name, content)
    fallback = False
    try:
        os.link(temporary, path)
    except FileExistsError:
        raise ValueError(f"同じ下書きが既に存在します: {draft_id}") from None
    except OSError as error:
        if error.errno in _LINK_UNSUPPORTED_ERRNOS:
            fallback = True
        else:
            raise
    finally:
        temporary.unlink(missing_ok=True)
    if fallback:
        if path.is_symlink():
            raise ValueError(f"シンボリックリンクには書き込めません: {path.name}")
        created = False
        try:
            with path.open("xb") as stream:
                created = True
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            raise ValueError(f"同じ下書きが既に存在します: {draft_id}") from None
        except BaseException:
            if created:
                path.unlink(missing_ok=True)
            raise
    return path


def _parse_draft_bytes(raw: bytes, name: str) -> Draft:
    try:
        draft = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError(f"下書きを JSON として読み取れません: {name}") from None
    if not isinstance(draft, dict):
        raise ValueError(f"下書きは JSON オブジェクトにしてください: {name}")
    return cast(Draft, draft)


def read_draft(path: Path) -> Draft:
    return _parse_draft_bytes(path.read_bytes(), path.name)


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


def history_of(draft: Draft) -> list[Draft]:
    history = draft.get("history")
    if not isinstance(history, list):
        raise ValueError(f"history は JSON 配列にしてください: {draft.get('id')}")
    return cast(list[Draft], history)


def channel_of(draft: Draft) -> str:
    """投稿先を返す。note 以外の下書きはすべて X 向け。"""
    if draft.get("kind") != NOTE_KIND:
        return "x"
    channel = meta_of(draft).get("channel")
    # "Threads" などの表記ゆれを X 扱いにすると、500字の検査をすり抜ける。
    if not isinstance(channel, str) or channel not in NOTE_CHANNELS:
        raise ValueError(f"channel は {' / '.join(NOTE_CHANNELS)} のどちらかにしてください")
    return channel


def validate_note_format(draft: Draft) -> None:
    """note の下書きのメタ情報と、投稿先ごとの文字数上限を確かめる。"""
    kind = draft.get("kind")
    if kind != NOTE_KIND:
        # "Note" などの表記ゆれを別の種別として通すと、note の検査をすべてすり抜ける。
        if isinstance(kind, str) and kind.strip().casefold() == NOTE_KIND:
            raise ValueError(f"kind は {NOTE_KIND} と正確に書いてください")
        return
    channel = channel_of(draft)
    slot = meta_of(draft).get("cta_slot")
    if not isinstance(slot, str) or slot not in CTA_SLOTS:
        raise ValueError(f"cta_slot は {' / '.join(CTA_SLOTS)} のどれかにしてください")
    if "answer_posts" in draft:
        raise ValueError("note の下書きに answer_posts は使えません")
    if channel == "threads":
        for index, post in enumerate(posts_of(draft), 1):
            if threads_length(post) > THREADS_CHAR_LIMIT:
                raise ValueError(
                    f"{index}件目の投稿が Threads の{THREADS_CHAR_LIMIT}字を超えています"
                    "（絵文字は UTF-8 のバイト数で数えます）"
                )


def validate_content(draft: Draft) -> None:
    """生成時と同じ条件で、空の投稿や長すぎる投稿を拒否する。"""
    validate_posts(posts_of(draft))
    if "answer_posts" in draft:
        validate_posts(answer_posts_of(draft))
    validate_note_format(draft)
    if draft.get("kind") == NOTE_KIND and (
        reasons := note_link_reasons(meta_of(draft), posts_of(draft))
    ):
        raise ValueError("、".join(reasons))


def has_placeholder(draft: Draft) -> bool:
    texts = [
        *posts_of(draft),
        *answer_posts_of(draft),
        str(meta_of(draft).get("note_markdown", "")),
    ]
    return any(placeholder in text for placeholder in PLACEHOLDERS for text in texts)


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
        raise ValueError(f"プレースホルダが残っています。{REAPPROVE}")
    check_approval(
        draft.get("kind"), meta_of(draft), posts_of(draft) + answer_posts_of(draft), sponsored
    )
    # 検査で拒否する場合に、出力したと誤解させる警告を出さない。
    if placeholder:
        print("警告: プレースホルダを残して出力します", file=sys.stderr)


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
                "プレースホルダが残っています。編集するか --allow-placeholder を指定してください"
            )
        check_approval(
            draft.get("kind"), meta_of(draft), posts_of(draft) + answer_posts_of(draft), sponsored
        )
        # 検査で拒否する場合に、承認したと誤解させる警告を出さない。
        if placeholder:
            print("警告: プレースホルダを残して承認します", file=sys.stderr)
            record["allow_placeholder"] = True
        record["content_sha256"] = approval_digest(draft)
    if action == "posted":
        draft["post_url"] = (
            validate_threads_post_url(url)
            if channel_of(draft) == "threads"
            else validate_post_url(url)
        )
    if action == "rejected" and not note.strip():
        raise ValueError("却下理由を入力してください")
    if action not in {"approved", "rejected", "posted"}:
        raise ValueError("不正な操作です")
    history = history_of(draft)
    draft["status"] = action
    history.append(record)
    save(queue_dir, draft)
    return draft


def edit(queue_dir: Path, draft_id: str) -> Draft:
    validate_draft_id(draft_id)
    draft_path = queue_dir / f"{draft_id}.json"
    if draft_path.is_symlink():
        raise ValueError(f"シンボリックリンクには書き込めません: {draft_path.name}")
    if not draft_path.is_file():
        raise ValueError(f"下書きが見つかりません: {draft_id}")
    # エディタ起動前のバイト列から復元し、保存前の競合比較と同一のスナップショットを使う。
    before_bytes = draft_path.read_bytes()
    draft = _parse_draft_bytes(before_bytes, draft_path.name)
    if draft.get("id") != draft_id:
        raise ValueError(f"下書きIDとファイル名が一致しません: {draft_path.name}")
    if draft.get("status") != "pending":
        raise ValueError("編集できるのは pending の下書きだけです")
    # エディタでの作業が無駄にならないよう、開く前に確かめる。
    meta = meta_of(draft)
    history = history_of(draft)
    posts_before = posts_of(draft)
    answers_before = answer_posts_of(draft) if "answer_posts" in draft else None
    editor = os.environ.get("EDITOR", "vi")
    try:
        command = shlex.split(editor)
    except ValueError:
        raise ValueError("EDITOR の書式が不正です") from None
    if not command:
        raise ValueError("EDITOR が空です")
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "posts.json"
        editable: object = (
            {"posts": posts_before, "answer_posts": answers_before}
            if answers_before is not None
            else posts_before
        )
        path.write_text(json.dumps(editable, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            subprocess.run([*command, str(path)], check=True)
        except subprocess.CalledProcessError as error:
            raise ValueError(
                f"エディタが異常終了したため保存を中止しました（終了コード {error.returncode}）"
            ) from None
        try:
            edited = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, RecursionError):
            raise ValueError("編集結果を JSON として読み取れません") from None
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
    # 自動リンクは承認時に検査する。ここで拒否すると、編集した内容が失われるため。
    validate_note_format(draft)
    if draft.get("kind") == "qa" and "note_markdown" in meta:
        meta["note_markdown"] = "# QA週刊ダイジェスト\n\n" + "\n\n".join(posts[1:]) + "\n"
    history.append({"at": now(), "action": "edited", "note": ""})
    if draft_path.is_symlink() or not draft_path.is_file():
        raise ValueError("編集中に下書きの状態または内容が変更されたため保存を中止しました")
    current_bytes = draft_path.read_bytes()
    if current_bytes != before_bytes:
        raise ValueError("編集中に下書きの状態または内容が変更されたため保存を中止しました")
    current = _parse_draft_bytes(current_bytes, draft_path.name)
    if current.get("status") != "pending":
        raise ValueError("編集中に下書きの状態または内容が変更されたため保存を中止しました")
    save(queue_dir, draft)
    return draft
