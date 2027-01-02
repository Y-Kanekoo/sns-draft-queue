"""CLI エントリ。"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Never, cast
from zoneinfo import ZoneInfo

from . import note
from .ai_hub import import_items, make_radar_weekly, read_radar
from .cert import make_daily
from .compliance import CTA_SLOTS, NOTE_CHANNELS
from .config import load_config
from .metrics import SORT_KEYS, Analysis, Bucket, Dimension, add, analyze, exit_code, judge
from .notify import notify
from .publish import publish
from .qa import make_weekly, read_db, read_rss
from .queue import Draft, edit, import_drafts, list_drafts, load, save_new, transition

LIST_TEXT_MAX = 60


class JapaneseParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "エラー: 引数を確認してください。--help で使い方を表示できます。\n")


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("日付は YYYY-MM-DD で指定してください") from error


def parse_positive(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,9}", value) or int(value) < 1:
        raise argparse.ArgumentTypeError("1以上の整数で指定してください")
    return int(value)


def display_metric(value: object) -> str:
    return "未記録" if value is None else str(value)


def display_rate(value: float | None) -> str:
    return "未記録" if value is None else f"{value:.2%}"


def _sanitize_list_label(value: str, max_len: int | None = LIST_TEXT_MAX) -> str:
    """改行や制御文字を可視化し、1件の下書きが別の行や状態に見えるのを防ぐ。"""
    safe = "".join(
        char
        if char.isprintable() and unicodedata.category(char) not in {"Cc", "Cf", "Cs", "Zl", "Zp"}
        else ascii(char)[1:-1]
        for char in value
    )
    return safe if max_len is None or len(safe) <= max_len else safe[: max_len - 1] + "…"


def _list_label(draft: Draft) -> str:
    """問題 ID・ツール ID・記事のスラッグのどれかを返す。壊れた meta で一覧全体を止めないよう、なければ空にする。"""
    meta = draft.get("meta")
    if isinstance(meta, dict):
        for key in ("question_id", "hub_id", "note_slug"):
            value = meta.get(key)
            if isinstance(value, str) and value.strip():
                return _sanitize_list_label(value.strip())
    return ""


def _list_line(draft: Draft) -> str:
    columns = [
        # ID はほかのコマンドへ渡すため、切り詰めない。
        _sanitize_list_label(str(draft["id"]), None),
        _sanitize_list_label(str(draft["status"])),
        _sanitize_list_label(str(draft["kind"])),
        _list_label(draft),
    ]
    return "  ".join(columns if columns[-1] else columns[:-1])


def _resolve_queue_dir(args: argparse.Namespace) -> Path:
    root_dir = cast(Path | None, getattr(args, "root_queue_dir", None))
    sub_dir = cast(Path | None, getattr(args, "sub_queue_dir", None))
    if args.command == "metrics":
        if root_dir is not None or sub_dir is not None:
            raise ValueError("metrics コマンドでは --queue-dir を指定できません")
        return Path("queue")
    if root_dir is not None and sub_dir is not None and root_dir != sub_dir:
        raise ValueError("--queue-dir に異なるディレクトリが複数指定されています")
    if sub_dir is not None:
        return sub_dir
    if root_dir is not None:
        return root_dir
    return Path("queue")


def parser() -> argparse.ArgumentParser:
    root = JapaneseParser(prog="sns-queue", description="承認付き SNS 下書きキュー")
    root.add_argument("--config", type=Path, default=None)
    root.add_argument("--queue-dir", dest="root_queue_dir", type=Path, default=None)
    queue_opt = JapaneseParser(add_help=False)
    queue_opt.add_argument("--queue-dir", dest="sub_queue_dir", type=Path, default=None)
    commands = root.add_subparsers(dest="command", required=True)

    cert = commands.add_parser("cert")
    cert_commands = cert.add_subparsers(dest="subcommand", required=True)
    daily = cert_commands.add_parser("daily", parents=[queue_opt])
    daily.add_argument("--source", required=True, type=Path)
    daily.add_argument("--exam", choices=("fe", "ap", "jstqb", "all"), default="all")
    daily.add_argument(
        "--date", type=parse_date, default=datetime.now(ZoneInfo("Asia/Tokyo")).date()
    )

    qa = commands.add_parser("qa")
    qa_commands = qa.add_subparsers(dest="subcommand", required=True)
    weekly = qa_commands.add_parser("weekly", parents=[queue_opt])
    feed_group = weekly.add_mutually_exclusive_group(required=True)
    feed_group.add_argument("--feed")
    feed_group.add_argument("--db", type=Path)
    weekly.add_argument(
        "--week-end", type=parse_date, default=datetime.now(ZoneInfo("Asia/Tokyo")).date()
    )
    weekly.add_argument("--top", type=int, default=5)

    ai_hub = commands.add_parser("ai-hub")
    ai_hub_commands = ai_hub.add_subparsers(dest="subcommand", required=True)
    hub_import = ai_hub_commands.add_parser("import", parents=[queue_opt])
    hub_import.add_argument("--input", required=True, type=Path)

    ai_radar = commands.add_parser("ai-radar")
    ai_radar_commands = ai_radar.add_subparsers(dest="subcommand", required=True)
    radar_weekly = ai_radar_commands.add_parser("weekly", parents=[queue_opt])
    radar_weekly.add_argument("--feed", required=True)
    radar_weekly.add_argument(
        "--week-end", type=parse_date, default=datetime.now(ZoneInfo("Asia/Tokyo")).date()
    )
    radar_weekly.add_argument("--top", type=int, default=5)

    note_parser = commands.add_parser("note")
    note_commands = note_parser.add_subparsers(dest="subcommand", required=True)
    note_draft = note_commands.add_parser("draft", parents=[queue_opt])
    note_draft.add_argument("--article", required=True)
    note_draft.add_argument("--source", type=Path)
    note_draft.add_argument("--hook-style", choices=note.HOOK_STYLES, default="problem")
    note_draft.add_argument("--note-url")
    note_daily = note_commands.add_parser("daily", parents=[queue_opt])
    note_daily.add_argument("--source", required=True, type=Path)
    note_daily.add_argument("--hook-style", choices=("auto", *note.HOOK_STYLES), default="auto")
    for command in (note_draft, note_daily):
        command.add_argument(
            "--date", type=parse_date, default=datetime.now(ZoneInfo("Asia/Tokyo")).date()
        )
        command.add_argument("--cta-slot", choices=CTA_SLOTS, default="reply")
        command.add_argument("--channel", choices=NOTE_CHANNELS, default="x")

    queue = commands.add_parser("queue")
    queue_commands = queue.add_subparsers(dest="subcommand", required=True)
    listing = queue_commands.add_parser("list", parents=[queue_opt])
    listing.add_argument("--status", choices=("pending", "approved", "rejected", "posted"))
    listing.add_argument("--kind", choices=("cert", "qa", "ai-hub", "ai-radar", "note"))
    show = queue_commands.add_parser("show", parents=[queue_opt])
    show.add_argument("id")
    approve = queue_commands.add_parser("approve", parents=[queue_opt])
    approve.add_argument("id")
    approve.add_argument("--note", default="")
    approve.add_argument("--allow-placeholder", action="store_true")
    reject = queue_commands.add_parser("reject", parents=[queue_opt])
    reject.add_argument("id")
    reject.add_argument("--reason", required=True)
    editing = queue_commands.add_parser("edit", parents=[queue_opt])
    editing.add_argument("id")
    posted = queue_commands.add_parser("mark-posted", parents=[queue_opt])
    posted.add_argument("id")
    posted.add_argument("--url", required=True)
    importing = queue_commands.add_parser("import", parents=[queue_opt])
    importing.add_argument("dir", type=Path)

    notification = commands.add_parser("notify", parents=[queue_opt])
    notification.add_argument("id", nargs="?")
    notification.add_argument("--pending", action="store_true")
    publication = commands.add_parser("publish", parents=[queue_opt])
    publication.add_argument("id")

    metrics = commands.add_parser("metrics")
    metrics_commands = metrics.add_subparsers(dest="subcommand", required=True)
    adding = metrics_commands.add_parser("add")
    adding.add_argument("--plan", choices=("A", "B", "N"), required=True)
    adding.add_argument("--date", type=parse_date, required=True)
    adding.add_argument("--impressions", type=int, required=True)
    for name in ("app-uu", "followers", "bookmarks", "link-clicks", "conversions"):
        adding.add_argument(f"--{name}", type=int)
    # 値は記録と集計で同じ条件を使うため、metrics.add の中で検証する。
    for name in ("likes", "revenue-jpy", "hook-style", "post-hour-jst"):
        adding.add_argument(f"--{name}", default="")
    adding.add_argument("--cta-slot", choices=CTA_SLOTS, default="")
    adding.add_argument("--post-id", default="")
    adding.add_argument("--note", default="")
    judging = metrics_commands.add_parser("judge")
    judging.add_argument("--plan", choices=("A", "B"), required=True)
    judging.add_argument("--start", type=parse_date, required=True)
    judging.add_argument("--days", type=int, default=30)
    judging.add_argument(
        "--today", type=parse_date, default=datetime.now(ZoneInfo("Asia/Tokyo")).date()
    )
    judging.add_argument("--json", action="store_true")
    # --queue-dir はどちらの位置に書いても、同じ説明と終了コード1で拒否する。
    queue_rejection = JapaneseParser(add_help=False)
    queue_rejection.add_argument(
        "--queue-dir", dest="sub_queue_dir", type=Path, help=argparse.SUPPRESS
    )
    analyzing = metrics_commands.add_parser("analyze", parents=[queue_rejection])
    analyzing.add_argument("--plan", choices=("A", "B", "N"))
    analyzing.add_argument("--start", type=parse_date)
    analyzing.add_argument("--end", type=parse_date)
    analyzing.add_argument("--min-samples", type=parse_positive, default=3)
    analyzing.add_argument("--sort-by", choices=SORT_KEYS, default="auto")
    analyzing.add_argument("--json", action="store_true")
    return root


METRIC_LABELS = {
    "conversions": "平均成約",
    "clicks": "平均クリック",
    "bookmarks": "平均保存",
    "impressions": "平均表示",
    "likes": "平均いいね",
    "revenue": "平均収益（円）",
    "ctr": "クリック率",
    "cvr": "成約率",
    "score": "スコア",
}
DIMENSION_LABELS = (
    ("by_hook_style", "hook_style", "フック型"),
    ("by_cta_slot", "cta_slot", "CTA配置"),
    ("by_time_slot", "time_slot", "時間帯（JST）"),
    ("by_hour_jst", "hour_jst", "時刻（JST）"),
)


def _display_value(bucket: Bucket, metric: str) -> str:
    value = bucket["values"][metric]
    shown = display_rate(value) if metric in {"ctr", "cvr"} or value is None else f"{value:.2f}"
    return f"{METRIC_LABELS[metric]} {shown}（記録 {bucket['recorded'][metric]} 件）"


def _analysis_lines(result: Analysis) -> list[str]:
    period = f"{result['start'] or '指定なし'}〜{result['end'] or '指定なし'}"
    lines = [
        f"対象: {result['total_rows']}件（プラン: {result['plan'] or 'すべて'}、期間: {period}）",
        f"注意: {result['caveat']}",
    ]
    dimensions: dict[str, Dimension] = {
        "by_hook_style": result["by_hook_style"],
        "by_cta_slot": result["by_cta_slot"],
        "by_time_slot": result["by_time_slot"],
        "by_hour_jst": result["by_hour_jst"],
    }
    for name, key, label in DIMENSION_LABELS:
        dimension = dimensions[name]
        metric = dimension["effective_sort_by"]
        lines.append(f"■ {label}（並べ替え: {metric}、属性なし: {dimension['untagged_rows']}件）")
        for rank, bucket in enumerate(dimension["ranked"], 1):
            lines.append(
                f"  {rank}. {bucket['key']}: {_display_value(bucket, metric)}、"
                f"投稿 {bucket['samples']} 件"
            )
        for bucket in dimension["insufficient"]:
            lines.append(
                f"  参考（記録不足）: {bucket['key']}: {_display_value(bucket, metric)}、"
                f"投稿 {bucket['samples']} 件"
            )
        best = result["recommendations"][key]
        if best is None:
            lines.append(f"  判定保留: 記録が {result['min_samples']} 件以上の区分がありません")
        elif not best["comparable"]:
            lines.append(f"  首位: {best['key']}（比較対象が1区分のみ）")
        elif best["tied"]:
            lines.append(
                f"  首位: {best['key']}（同じ値の区分あり。記録件数・投稿数・名前順で表示）"
            )
        else:
            lines.append(f"  首位: {best['key']}")
    return lines


def run(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    queue_dir = _resolve_queue_dir(args)
    if args.command == "cert":
        draft = make_daily(args.source, args.exam, args.date, queue_dir, config)
        path = save_new(queue_dir, draft)
        print(f"下書きを保存しました: {path}")
    elif args.command == "qa":
        articles = read_rss(args.feed) if args.feed else read_db(args.db)
        draft = make_weekly(articles, args.week_end, args.top, config)
        path = save_new(queue_dir, draft)
        print(f"下書きを保存しました: {path}")
    elif args.command == "ai-hub":
        today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
        outcome = import_items(queue_dir, args.input, today, config)
        print(
            f"取込: {len(outcome.imported)}件、重複をスキップ: {outcome.duplicates}件、"
            f"X以外をスキップ: {outcome.other_channels}件、却下: {len(outcome.rejected)}件"
        )
        for draft_id in outcome.imported:
            print(f"  {draft_id}")
        for label, reason in outcome.rejected:
            print(f"却下: {label}: {reason}", file=sys.stderr)
        return 1 if outcome.rejected else 0
    elif args.command == "ai-radar":
        draft = make_radar_weekly(read_radar(args.feed), args.week_end, args.top, config)
        path = save_new(queue_dir, draft)
        print(f"下書きを保存しました: {path}")
    elif args.command == "note":
        if args.subcommand == "draft":
            draft = note.make_draft(
                args.article,
                args.source,
                args.date,
                queue_dir,
                config,
                args.hook_style,
                args.cta_slot,
                args.channel,
                args.note_url,
            )
        else:
            draft = note.make_daily(
                args.source,
                args.date,
                queue_dir,
                config,
                args.hook_style,
                args.cta_slot,
                args.channel,
            )
        path = save_new(queue_dir, draft)
        print(f"下書きを保存しました: {path}")
    elif args.command == "queue":
        if args.subcommand == "import":
            imported, skipped = import_drafts(queue_dir, args.dir)
            print(f"取込: {imported}件、既存IDをスキップ: {skipped}件")
        elif args.subcommand == "list":
            for draft in list_drafts(queue_dir, args.status, args.kind):
                print(_list_line(draft))
        elif args.subcommand == "show":
            print(json.dumps(load(queue_dir, args.id), ensure_ascii=False, indent=2))
        elif args.subcommand == "edit":
            edit(queue_dir, args.id)
            print("下書きを更新しました")
        else:
            action = {"approve": "approved", "reject": "rejected", "mark-posted": "posted"}[
                args.subcommand
            ]
            transition(
                queue_dir,
                args.id,
                action,
                getattr(args, "note", getattr(args, "reason", "")),
                getattr(args, "allow_placeholder", False),
                getattr(args, "url", ""),
                config.sponsored,
            )
            print(f"状態を {action} に変更しました")
    elif args.command == "notify":
        if bool(args.id) == bool(args.pending):
            raise ValueError("ID または --pending のどちらかを指定してください")
        drafts = list_drafts(queue_dir, "pending") if args.pending else [load(queue_dir, args.id)]
        for draft in drafts:
            if draft["status"] != "pending":
                raise ValueError("通知できるのは pending の下書きだけです")
            paths = notify(draft, os.environ.get("DISCORD_WEBHOOK_URL"), Path("outbox/discord"))
            print(
                f"通知を処理しました: {draft['id']}"
                + (f" ({', '.join(map(str, paths))})" if paths else "")
            )
    elif args.command == "publish":
        published_paths = publish(load(queue_dir, args.id), Path("outbox/x"), config.sponsored)
        print(f"公開用ファイルを保存しました: {published_paths[0]}, {published_paths[1]}")
    elif args.command == "metrics":
        path = Path("metrics/metrics.csv")
        if args.subcommand == "add":
            numeric = (
                "impressions",
                "app_uu",
                "followers",
                "bookmarks",
                "link_clicks",
                "conversions",
            )
            if any(getattr(args, name) is not None and getattr(args, name) < 0 for name in numeric):
                raise ValueError("指標には0以上の値を指定してください")
            row = {
                "date": args.date.isoformat(),
                "plan": args.plan,
                "post_id": args.post_id,
                "note": args.note,
                "likes": args.likes,
                "hook_style": args.hook_style,
                "cta_slot": args.cta_slot,
                "post_hour_jst": args.post_hour_jst,
                "revenue_jpy": args.revenue_jpy,
            }
            row.update(
                {
                    name: "" if getattr(args, name) is None else str(getattr(args, name))
                    for name in numeric
                }
            )
            add(path, row)
            print(f"指標を記録しました: {path}")
        elif args.subcommand == "analyze":
            analysis = analyze(
                path, args.plan, args.start, args.end, args.min_samples, args.sort_by
            )
            if args.json:
                print(json.dumps(analysis, ensure_ascii=False))
            else:
                print("\n".join(_analysis_lines(analysis)))
        else:
            result = judge(path, args.plan, args.start, args.days, args.today, config)
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                print(f"判定: {result['result']}（{result['start']}〜{result['end']}）")
                print(
                    f"件数: {result['rows']}、平均表示数: {display_metric(result['impressions_average'])}、アプリUU: {result['app_uu']}、フォロワー: {display_metric(result['followers'])}"
                )
                print(
                    f"保存率: {display_metric(result['bookmark_rate'])}（参考目安: {config.bookmark_rate_reference:.0%}）"
                )
                kpi = result.get("monetization")
                if kpi is not None:
                    print(
                        f"収益化KPI: リンククリック: {display_metric(kpi['link_clicks'])}、成約: {display_metric(kpi['conversions'])}、クリック率: {display_rate(kpi['click_through_rate'])}、成約率: {display_rate(kpi['conversion_rate'])}"
                    )
                if result["result"] == "PENDING":
                    print(
                        f"残り{result['days_remaining']}日、必要ペース: アプリUU/日={display_metric(result['needed_app_uu_per_day'])}、フォロワー/日={display_metric(result['needed_followers_per_day'])}、今後1日1投稿なら平均表示数/投稿={display_metric(result['needed_impressions_per_future_post'])}"
                    )
            return exit_code(result["result"])
    return 0


def main() -> int:
    args = parser().parse_args()
    try:
        return run(args)
    except (ValueError, OSError, KeyError, IndexError) as error:
        print(f"エラー: {error}", file=sys.stderr)
        return 1
