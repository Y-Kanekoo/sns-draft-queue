"""30日検証の記録と判定。"""

from __future__ import annotations

import csv
import os
import shutil
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import NotRequired, TypedDict

from .config import Config

# 旧形式の CSV と列位置を揃えるため、収益化の列は末尾に置く。
MONETIZATION_FIELDS = ("link_clicks", "conversions")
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
)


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


def read_header(path: Path) -> list[str]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8", newline="") as stream:
        return next(csv.reader(stream), [])


def extend_header(path: Path, header: list[str]) -> None:
    """既存の行を保ったまま列を増やす。途中で失敗しても元のファイルを残す。"""
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", newline="", dir=path.parent, delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            writer = csv.DictWriter(stream, fieldnames=header, restval="")
            writer.writeheader()
            writer.writerows(read(path))
            stream.close()
            # 一時ファイルは 0600 で作られるため、元の権限に揃える。
            shutil.copymode(path, temporary)
            os.replace(temporary, path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise


def add(path: Path, row: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = read_header(path)
    header = existing or list(FIELDS)
    missing = [field for field in FIELDS if field not in header and row.get(field)]
    if missing:
        header = [*header, *missing]
        extend_header(path, header)
    with path.open("a", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=header)
        if not existing:
            writer.writeheader()
        writer.writerow({field: row.get(field, "") for field in header})


def read(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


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
