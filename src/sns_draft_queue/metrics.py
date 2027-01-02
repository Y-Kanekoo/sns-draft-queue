"""30日検証の記録と判定、投稿属性ごとの集計。"""

from __future__ import annotations

import csv
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import NotRequired, TypedDict

from .compliance import CTA_SLOTS
from .config import Config

# 旧形式の CSV と列位置を揃えるため、後から加えた列は末尾に置く。
MONETIZATION_FIELDS = ("link_clicks", "conversions")
ATTRIBUTION_FIELDS = ("likes", "hook_style", "cta_slot", "post_hour_jst", "revenue_jpy")
FIELDS = (
    "date",
    "plan",
    "post_id",
    "impressions",
    "app_uu",
    "followers",
    "bookmarks",
    "note",
    *MONETIZATION_FIELDS,
    *ATTRIBUTION_FIELDS,
)
REQUIRED_FIELDS = frozenset({"date", "plan"})
# N は note の投稿。A / B の GO/NO-GO 判定に混ざらないよう、別のプランとして記録する。
VALID_PLANS = frozenset({"A", "B", "N"})
COUNT_FIELDS = (
    "impressions",
    "app_uu",
    "followers",
    "bookmarks",
    "link_clicks",
    "conversions",
    "likes",
    "revenue_jpy",
)
MAX_METRIC_INT = 10**12
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
DIGITS_RE = re.compile(r"[0-9]+")
HOOK_STYLE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


class Monetization(TypedDict):
    link_clicks: int | None
    conversions: int | None
    click_through_rate: float | None
    conversion_rate: float | None


class Judgment(TypedDict):
    result: str
    plan: str
    start: str
    end: str
    rows: int
    impressions_average: float | None
    app_uu: int
    followers: int | None
    bookmark_rate: float | None
    days_remaining: int
    needed_app_uu_per_day: float | None
    needed_followers_per_day: float | None
    needed_impressions_per_future_post: float | None
    monetization: NotRequired[Monetization]


def _validate_header(header: list[str], path: Path) -> list[str]:
    if not REQUIRED_FIELDS.issubset(header):
        raise ValueError(f"指標 CSV の見出しが不正です（date と plan が必要です）: {path}")
    return header


def _needs_newline(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    with path.open("rb") as stream:
        stream.seek(-1, os.SEEK_END)
        return stream.read(1) not in {b"\n", b"\r"}


def _read_rows_with_lineno(path: Path) -> tuple[list[str], list[tuple[int, dict[str, str]]]]:
    """見出しと、各レコードが始まる物理行番号つきの行を返す。

    引用符の中で改行するセルがあると reader.line_num はレコードの最終行を指すため、
    読み込む前の値から開始行を求める。空行は読み飛ばす。
    """
    start = 1
    rows: list[tuple[int, dict[str, str]]] = []
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            header = _validate_header(next(reader, []), path)
            while True:
                start = reader.line_num + 1
                raw_row = next(reader, None)
                if raw_row is None:
                    return header, rows
                if not raw_row:
                    continue
                if len(raw_row) != len(header):
                    raise ValueError(
                        f"指標 CSV の{start}行目の列数が不正です"
                        f"（見出し {len(header)} 列、この行 {len(raw_row)} 列）: {path}"
                    )
                rows.append((start, dict(zip(header, raw_row, strict=True))))
    except csv.Error:
        raise ValueError(f"指標 CSV を読み取れません（{start}行目から）: {path}") from None
    except UnicodeDecodeError:
        raise ValueError(f"指標 CSV を読み取れません: {path}") from None


def read_header(path: Path) -> list[str]:
    if not path.is_file() or path.stat().st_size == 0:
        return []
    # ファイル末尾まで走査し、引用符の閉じ忘れや列数の不一致を追記前に検出する。
    return _read_rows_with_lineno(path)[0]


@dataclass(frozen=True)
class MetricRow:
    """検証済みの1行。未記録の値は None にする。"""

    date: str
    plan: str
    counts: Mapping[str, int | None]
    hook_style: str | None
    cta_slot: str | None
    post_hour_jst: int | None


def _parse_count(row: Mapping[str, str], name: str, limit: int = MAX_METRIC_INT) -> int | None:
    value = row.get(name, "")
    if value == "":
        return None
    # 桁数の多い文字列は int() 自体が失敗するため、変換の前に長さで弾く。
    digits = value.lstrip("0") or "0"
    if (
        not DIGITS_RE.fullmatch(value)
        or len(digits) > len(str(limit))
        or (number := int(digits)) > limit
    ):
        raise ValueError(f"{name} は 0〜{limit} の整数で指定してください")
    return number


def parse_row(row: Mapping[str, str]) -> MetricRow:
    """記録時と集計時に共通の条件で、1行の値を厳密に検証する。"""
    day = row.get("date", "")
    try:
        # fromisoformat は 20270102 なども受け付けるため、先に形を確かめる。
        if not DATE_RE.fullmatch(day):
            raise ValueError
        date.fromisoformat(day)
    except ValueError:
        raise ValueError("date は YYYY-MM-DD の実在する日付で指定してください") from None
    plan = row.get("plan", "")
    if plan not in VALID_PLANS:
        raise ValueError(f"plan は {' / '.join(sorted(VALID_PLANS))} で指定してください")
    hook_style = row.get("hook_style", "")
    if hook_style and not HOOK_STYLE_RE.fullmatch(hook_style):
        raise ValueError("hook_style は英小文字・数字・_・- の32字以内で指定してください")
    cta_slot = row.get("cta_slot", "")
    if cta_slot and cta_slot not in CTA_SLOTS:
        raise ValueError(f"cta_slot は {' / '.join(CTA_SLOTS)} で指定してください")
    return MetricRow(
        date=day,
        plan=plan,
        counts={name: _parse_count(row, name) for name in COUNT_FIELDS},
        hook_style=hook_style or None,
        cta_slot=cta_slot or None,
        post_hour_jst=_parse_count(row, "post_hour_jst", 23),
    )


def extend_header(path: Path, header: list[str]) -> None:
    """既存の行を保ったまま列を増やす。途中で失敗しても元のファイルを残す。"""
    if path.is_symlink():
        raise ValueError(f"シンボリックリンクには書き込めません: {path.name}")
    rows = read(path)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", newline="", dir=path.parent, delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            writer = csv.DictWriter(stream, fieldnames=header, restval="")
            writer.writeheader()
            writer.writerows(rows)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            # 一時ファイルは 0600 で作られるため、元の権限に揃える。
            shutil.copymode(path, temporary)
            os.replace(temporary, path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise


def add(path: Path, row: dict[str, str]) -> None:
    if path.is_symlink():
        raise ValueError(f"シンボリックリンクには書き込めません: {path.name}")
    parse_row(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = read_header(path)
    header = existing or list(FIELDS)
    missing = [field for field in FIELDS if field not in header and row.get(field)]
    if missing:
        header = [*header, *missing]
        extend_header(path, header)
    need_newline = bool(existing) and _needs_newline(path)
    with path.open("a", encoding="utf-8", newline="") as stream:
        if need_newline:
            stream.write("\r\n")
        writer = csv.DictWriter(stream, fieldnames=header)
        if not existing:
            writer.writeheader()
        writer.writerow({field: row.get(field, "") for field in header})


def read(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    if path.is_file() and path.stat().st_size == 0:
        return []
    return [row for _, row in _read_rows_with_lineno(path)[1]]


def summarize_monetization(rows: list[dict[str, str]]) -> Monetization | None:
    """率は分子と分母の両方がある行だけで計算する。どちらの指標も未記録なら None。"""

    def value(row: dict[str, str], name: str) -> int | None:
        # 旧形式の CSV には列そのものがない。
        return int(row[name]) if row.get(name) else None

    def total(name: str) -> int | None:
        recorded = [number for row in rows if (number := value(row, name)) is not None]
        return sum(recorded) if recorded else None

    def rate(numerator: str, denominator: str) -> float | None:
        pairs = [
            (top, bottom)
            for row in rows
            if (top := value(row, numerator)) is not None
            and (bottom := value(row, denominator)) is not None
        ]
        base = sum(bottom for _, bottom in pairs)
        return sum(top for top, _ in pairs) / base if base else None

    clicks = total("link_clicks")
    conversions = total("conversions")
    if clicks is None and conversions is None:
        return None
    return Monetization(
        link_clicks=clicks,
        conversions=conversions,
        click_through_rate=rate("link_clicks", "impressions"),
        conversion_rate=rate("conversions", "link_clicks"),
    )


def judge(path: Path, plan: str, start: date, days: int, today: date, config: Config) -> Judgment:
    if days < 1:
        raise ValueError("--days は1以上にしてください")
    end = start + timedelta(days=days - 1)
    rows = [
        row
        for row in read(path)
        if row["plan"] == plan and start.isoformat() <= row["date"] <= min(end, today).isoformat()
    ]
    impressions = [int(row["impressions"]) for row in rows if row["impressions"] != ""]
    bookmarks = [int(row["bookmarks"]) for row in rows if row["bookmarks"] != ""]
    app_uu = sum(int(row["app_uu"]) for row in rows if row["app_uu"] != "")
    followers_rows = [row for row in rows if row["followers"] != ""]
    latest = (
        max(enumerate(followers_rows), key=lambda item: (item[1]["date"], item[0]))[1]
        if followers_rows
        else None
    )
    followers = int(latest["followers"]) if latest else None
    average = sum(impressions) / len(impressions) if impressions else None
    bookmark_rate = sum(bookmarks) / sum(impressions) if impressions and sum(impressions) else None
    remaining = max((end - today).days, 0)
    impression_target = config.b_avg_impressions if plan == "B" else config.a_avg_impressions
    future_impressions = (
        round(
            max(impression_target * (len(impressions) + remaining) - sum(impressions), 0)
            / remaining,
            2,
        )
        if remaining
        else None
    )
    if not rows:
        result = "NO_DATA"
    elif today < end:
        result = "PENDING"
    elif plan == "B":
        result = (
            "GO"
            if app_uu >= config.b_app_uu
            and average is not None
            and average >= config.b_avg_impressions
            else "NO-GO"
        )
    else:
        result = (
            "GO"
            if (followers is not None and followers >= config.a_followers)
            or (average is not None and average >= config.a_avg_impressions)
            else "NO-GO"
        )
    judgment = Judgment(
        result=result,
        plan=plan,
        start=start.isoformat(),
        end=end.isoformat(),
        rows=len(rows),
        impressions_average=average,
        app_uu=app_uu,
        followers=followers,
        bookmark_rate=bookmark_rate,
        days_remaining=remaining,
        needed_app_uu_per_day=round(max(config.b_app_uu - app_uu, 0) / remaining, 2)
        if remaining and plan == "B"
        else None,
        needed_followers_per_day=round(max(config.a_followers - (followers or 0), 0) / remaining, 2)
        if remaining and plan == "A"
        else None,
        needed_impressions_per_future_post=future_impressions,
    )
    monetization = summarize_monetization(rows)
    if monetization is not None:
        judgment["monetization"] = monetization
    return judgment


def exit_code(result: str) -> int:
    return {"GO": 0, "NO-GO": 1, "PENDING": 2, "NO_DATA": 3}[result]


CAVEAT = "集計結果は相関であり因果関係を示すものではありません"
AUTO_SORT_ORDER = ("conversions", "clicks", "bookmarks", "impressions")
SORT_KEYS = ("auto", *AUTO_SORT_ORDER, "ctr", "cvr", "revenue", "score")
SCORE_FORMULA = (
    "10*conversions + 2*clicks + 1*bookmarks + 0.2*likes + 0.005*impressions"
    "（1投稿あたりの平均。記録が min_samples 件に満たない項は加えない）"
)
SCORE_WEIGHTS = {
    "conversions": 10.0,
    "clicks": 2.0,
    "bookmarks": 1.0,
    "likes": 0.2,
    "impressions": 0.005,
}
# 集計での指標名と、対応する CSV の列。
AVERAGE_COLUMNS = {
    "impressions": "impressions",
    "likes": "likes",
    "bookmarks": "bookmarks",
    "clicks": "link_clicks",
    "conversions": "conversions",
    "revenue": "revenue_jpy",
}
RATE_COLUMNS = {
    "bookmark_rate": ("bookmarks", "impressions"),
    "ctr": ("link_clicks", "impressions"),
    "cvr": ("conversions", "link_clicks"),
}
TIME_SLOTS = ("06-09", "10-13", "14-17", "18-21", "22-01", "02-05")


class Bucket(TypedDict):
    key: str
    samples: int
    # 指標ごとの記録件数。率は、分子と分母の両方を記録した行の件数。
    recorded: dict[str, int]
    totals: dict[str, int | None]
    # 平均と率、スコア。平均の分母は、その指標を記録した行だけ。
    values: dict[str, float | None]


class Dimension(TypedDict):
    tagged_rows: int
    untagged_rows: int
    effective_sort_by: str
    ranked: list[Bucket]
    insufficient: list[Bucket]


class Recommendation(TypedDict):
    key: str
    samples: int
    recorded: int
    sort_by: str
    value: float
    comparable: bool
    tied: bool


class Analysis(TypedDict):
    plan: str | None
    start: str | None
    end: str | None
    min_samples: int
    sort_by: str
    score_formula: str
    caveat: str
    total_rows: int
    totals: dict[str, int | None]
    by_hook_style: Dimension
    by_cta_slot: Dimension
    by_time_slot: Dimension
    by_hour_jst: Dimension
    recommendations: dict[str, Recommendation | None]


def time_slot(hour: int) -> str:
    """JST の時刻を、06時から始まる4時間ごとの区分にする。"""
    return TIME_SLOTS[(hour - 6) % 24 // 4]


def _recorded(rows: Iterable[MetricRow], column: str) -> list[int]:
    return [value for row in rows if (value := row.counts[column]) is not None]


def _total(rows: list[MetricRow], column: str) -> int | None:
    numbers = _recorded(rows, column)
    return sum(numbers) if numbers else None


def _summarize(key: str, rows: list[MetricRow], min_samples: int) -> Bucket:
    recorded: dict[str, int] = {}
    totals: dict[str, int | None] = {}
    values: dict[str, float | None] = {}
    for name, column in AVERAGE_COLUMNS.items():
        numbers = _recorded(rows, column)
        recorded[name] = len(numbers)
        totals[name] = sum(numbers) if numbers else None
        values[name] = sum(numbers) / len(numbers) if numbers else None
    for name, (top, bottom) in RATE_COLUMNS.items():
        pairs = [
            (numerator, denominator)
            for row in rows
            if (numerator := row.counts[top]) is not None
            and (denominator := row.counts[bottom]) is not None
        ]
        base = sum(denominator for _, denominator in pairs)
        recorded[name] = len(pairs)
        values[name] = sum(numerator for numerator, _ in pairs) / base if base else None
    # 1件だけの大きな値でスコアが膨らまないよう、記録件数が足りる項だけを足す。
    terms = [
        (recorded[name], weight * value)
        for name, weight in SCORE_WEIGHTS.items()
        if recorded[name] >= min_samples and (value := values[name]) is not None
    ]
    recorded["score"] = max((count for count, _ in terms), default=0)
    values["score"] = sum(term for _, term in terms) if terms else None
    return Bucket(key=key, samples=len(rows), recorded=recorded, totals=totals, values=values)


def _qualifies(bucket: Bucket, metric: str, min_samples: int) -> bool:
    return bucket["recorded"][metric] >= min_samples and bucket["values"][metric] is not None


def _choose_metric(buckets: list[Bucket], min_samples: int) -> str:
    """成約に近い指標から順に、比較できる区分が2つ以上（なければ1つ以上）あるものを選ぶ。"""
    for needed in (2, 1):
        for metric in AUTO_SORT_ORDER:
            if sum(_qualifies(bucket, metric, min_samples) for bucket in buckets) >= needed:
                return metric
    return "impressions"


def _build_dimension(
    rows: list[MetricRow],
    key_of: Callable[[MetricRow], str | None],
    sort_by: str,
    min_samples: int,
) -> Dimension:
    groups: dict[str, list[MetricRow]] = {}
    for row in rows:
        # 属性が空欄の行は、どの区分にも入れず untagged_rows として数える。
        if (key := key_of(row)) is not None:
            groups.setdefault(key, []).append(row)
    buckets = [_summarize(key, groups[key], min_samples) for key in sorted(groups)]
    metric = _choose_metric(buckets, min_samples) if sort_by == "auto" else sort_by

    def order(bucket: Bucket) -> tuple[float, int, int, str]:
        # 同点は、記録件数の多い順、投稿数の多い順、区分名の昇順で決める。
        value = bucket["values"][metric]
        return (-(value or 0.0), -bucket["recorded"][metric], -bucket["samples"], bucket["key"])

    tagged = sum(bucket["samples"] for bucket in buckets)
    return Dimension(
        tagged_rows=tagged,
        untagged_rows=len(rows) - tagged,
        effective_sort_by=metric,
        ranked=sorted((b for b in buckets if _qualifies(b, metric, min_samples)), key=order),
        insufficient=[b for b in buckets if not _qualifies(b, metric, min_samples)],
    )


def _recommend(dimension: Dimension) -> Recommendation | None:
    ranked = dimension["ranked"]
    if not ranked:
        return None
    metric = dimension["effective_sort_by"]
    top = ranked[0]
    value = top["values"][metric]
    if value is None:
        return None
    return Recommendation(
        key=top["key"],
        samples=top["samples"],
        recorded=top["recorded"][metric],
        sort_by=metric,
        value=value,
        comparable=len(ranked) >= 2,
        tied=len(ranked) >= 2 and ranked[1]["values"][metric] == value,
    )


def analyze(
    path: Path,
    plan: str | None = None,
    start: date | None = None,
    end: date | None = None,
    min_samples: int = 3,
    sort_by: str = "auto",
) -> Analysis:
    """投稿の属性ごとに指標を集計する。CSV には書き込まない。"""
    if min_samples < 1:
        raise ValueError("--min-samples は1以上にしてください")
    if sort_by not in SORT_KEYS:
        raise ValueError(f"--sort-by は {' / '.join(SORT_KEYS)} で指定してください")
    if plan is not None and plan not in VALID_PLANS:
        raise ValueError(f"--plan は {' / '.join(sorted(VALID_PLANS))} で指定してください")
    if start is not None and end is not None and start > end:
        raise ValueError("--start は --end 以前の日付にしてください")
    rows: list[MetricRow] = []
    if path.exists() and not (path.is_file() and path.stat().st_size == 0):
        # 対象外の期間やプランの行も検証し、壊れた CSV を見落とさない。
        for number, raw in _read_rows_with_lineno(path)[1]:
            try:
                row = parse_row(raw)
            except ValueError as error:
                raise ValueError(f"指標 CSV の{number}行目が不正です: {error}: {path}") from None
            if (
                (plan is None or row.plan == plan)
                and (start is None or row.date >= start.isoformat())
                and (end is None or row.date <= end.isoformat())
            ):
                rows.append(row)

    def by_slot(row: MetricRow) -> str | None:
        return None if row.post_hour_jst is None else time_slot(row.post_hour_jst)

    def by_hour(row: MetricRow) -> str | None:
        return None if row.post_hour_jst is None else f"{row.post_hour_jst:02d}"

    hook_style = _build_dimension(rows, lambda row: row.hook_style, sort_by, min_samples)
    cta_slot = _build_dimension(rows, lambda row: row.cta_slot, sort_by, min_samples)
    slots = _build_dimension(rows, by_slot, sort_by, min_samples)
    hours = _build_dimension(rows, by_hour, sort_by, min_samples)
    return Analysis(
        plan=plan,
        start=start.isoformat() if start else None,
        end=end.isoformat() if end else None,
        min_samples=min_samples,
        sort_by=sort_by,
        score_formula=SCORE_FORMULA,
        caveat=CAVEAT,
        total_rows=len(rows),
        totals={name: _total(rows, column) for name, column in AVERAGE_COLUMNS.items()},
        by_hook_style=hook_style,
        by_cta_slot=cta_slot,
        by_time_slot=slots,
        by_hour_jst=hours,
        recommendations={
            "hook_style": _recommend(hook_style),
            "cta_slot": _recommend(cta_slot),
            "time_slot": _recommend(slots),
            "hour_jst": _recommend(hours),
        },
    )
