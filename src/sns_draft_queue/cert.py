"""cert-study の選択式問題から下書きを作る。"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path
from typing import cast
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from .config import Config, check_cert_url_style
from .feeds import check_url
from .queue import Draft, create_draft, list_drafts, meta_of
from .xtext import LIMIT, cert_weighted_length, pack_blocks

EXAMS = ("fe", "ap", "jstqb")
_LEADING_BLANK_LINES_RE = re.compile(r"^(?:[^\S\n]*\n)+")


def load_questions(source: Path, exam: str) -> tuple[str, list[Draft]]:
    root = source / "content" / exam
    info = cast(Draft, json.loads((root / "exam.json").read_text(encoding="utf-8")))
    questions: list[Draft] = []
    for path in sorted((root / "questions").glob("*.json")):
        items = cast(list[Draft], json.loads(path.read_text(encoding="utf-8")))
        questions.extend(
            q
            for q in items
            if q.get("status") == "verified"
            and q.get("origin") == "original"
            and q.get("type") in {"mcq", "multi"}
        )
    return str(info["shortName"]), sorted(questions, key=lambda q: str(q["id"]))


def choose_question(questions: list[Draft], day: date, used_ids: set[str]) -> Draft:
    available = [q for q in questions if str(q["id"]) not in used_ids] or questions
    if not available:
        raise ValueError("投稿対象の問題がありません")
    ranked = sorted(
        available, key=lambda q: hashlib.sha256(f"{day.isoformat()}:{q['id']}".encode()).hexdigest()
    )
    return ranked[0]


def _build_question_url(app_url: str, exam: str, question_id: str, config: Config) -> str:
    """設定の URL を正規化し、計測用の UTM を付けたリンクを作る。"""
    if question_id.strip() in {"", ".", ".."}:
        raise ValueError("不正な問題IDです")
    check_cert_url_style(config.cert_url_style)
    parts = urlsplit(check_url(app_url, f"apps.{exam}"))
    utm = {
        "utm_source": config.utm_source,
        "utm_medium": config.utm_medium,
        "utm_campaign": config.utm_campaign,
        "utm_content": question_id,
    }
    kept = [pair for pair in parse_qsl(parts.query, keep_blank_values=True) if pair[0] not in utm]
    path = parts.path.rstrip("/")
    if config.cert_url_style == "ssr":
        path += f"/q/{quote(question_id, safe='')}"
    query = urlencode([*kept, *utm.items()])
    return urlunsplit(parts._replace(path=path, query=query, fragment=""))


def _read_code(question: Draft) -> str:
    """改行だけを整える。1行目から字下げされたコードがあるため、行頭の空白は残す。"""
    raw = question.get("code")
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("問題の code は文字列で指定してください")
    code = _LEADING_BLANK_LINES_RE.sub("", raw.replace("\r\n", "\n").replace("\r", "\n")).rstrip()
    return code if code.strip() else ""


def make_daily(source: Path, exam: str, day: date, queue_dir: Path, config: Config) -> Draft:
    selected_exam = EXAMS[day.toordinal() % len(EXAMS)] if exam == "all" else exam
    short_name, questions = load_questions(source, selected_exam)
    used = {
        question_id
        for draft in list_drafts(queue_dir)
        if isinstance((question_id := meta_of(draft).get("question_id")), str)
    }
    question = choose_question(questions, day, used)
    question_id = str(question["id"])
    choices = cast(list[str], question["choices"])
    letters = "ABCDE"
    choice_lines = [f"{letters[index]}. {choice}" for index, choice in enumerate(choices)]
    url = _build_question_url(config.apps[selected_exam], selected_exam, question_id, config)
    prefix = "PR\n" if config.sponsored else ""
    code = _read_code(question)
    problem = f"【{short_name} 1日1問】\n{question['question']}"
    if question["type"] == "multi" and "つ選べ" not in problem:
        count = len(cast(list[int], question.get("answers", [])))
        problem += f"\n正しいものを{count}つ選べ。"
    # 行の途中で切れないよう、1投稿に収まらないコードは行ごとに渡す。
    code_blocks = [code] if cert_weighted_length(code) <= LIMIT else code.splitlines()
    sections = [
        prefix + problem,
        *code_blocks,
        *(
            ["\n".join(choice_lines)]
            if cert_weighted_length("\n".join(choice_lines)) <= LIMIT
            else choice_lines
        ),
        f"{config.answer_hint}\n{config.original_label}\n{config.app_label}: {url}\n{' '.join(config.hashtags[selected_exam])}",
    ]
    posts = pack_blocks(sections, measure=cert_weighted_length)
    correct = (
        cast(list[int], question["answers"])
        if question["type"] == "multi"
        else [cast(int, question["answer"])]
    )
    answer = "・".join(letters[index] for index in correct)
    notes = cast(list[str], question.get("choiceNotes", []))
    answer_blocks = [f"【解答】{answer}\n{question['explanation']}"]
    answer_blocks.extend(f"{letters[index]}: {note}" for index, note in enumerate(notes))
    label_length = cert_weighted_length("\n" + config.ai_label)
    if label_length >= LIMIT:
        raise ValueError("AIラベルが長すぎます")
    last_block = answer_blocks.pop()
    if cert_weighted_length(last_block) + label_length > LIMIT:
        last_parts = pack_blocks([last_block], LIMIT - label_length, measure=cert_weighted_length)
        answer_blocks.extend(last_parts[:-1])
        last_block = last_parts[-1]
    answer_blocks.append(last_block + "\n" + config.ai_label)
    answer_posts = pack_blocks(answer_blocks, measure=cert_weighted_length)
    diagram = (
        "┌ "
        + f"{short_name} 1日1問"
        + " ┐\n│ "
        + str(question["question"])
        + ("\n│ " + code if code else "")
        + "\n"
        + "\n".join("│ " + line for line in choice_lines)
        + "\n└ 正解は伏せる ┘"
    )
    meta: Draft = {
        "question_id": question_id,
        "exam": selected_exam,
        "topic": question["topic"],
        "source": "cert-study オリジナル問題",
        "generated_at": None,
        "diagram_text": diagram,
        "diagram_memo": "画像カードでは正解を載せず、文字の可読性と余白を確認する。"
        + config.ai_label,
    }
    draft = create_draft("cert", day.isoformat(), question_id, posts, meta, answer_posts)
    meta["generated_at"] = draft["created_at"]
    return draft
