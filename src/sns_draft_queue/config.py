"""TOML 設定。"""

from __future__ import annotations

import tomllib
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path("config.toml")
# ssr は問題ごとのページ（/q/<id>）、app は学習アプリのトップへリンクする。
CERT_URL_STYLES = ("ssr", "app")
# apps と display.hashtags のキーは試験名なので、Config の既定値と照合する。
SECTION_KEYS = {
    "utm": {"source", "medium", "campaign"},
    "display": {
        "hashtags",
        "app_label",
        "ai_label",
        "original_label",
        "answer_hint",
        "sponsored",
        "cert_url_style",
    },
    "qa": {"rss_url"},
    "ai_radar": {"site_url", "campaign"},
    "metrics": {
        "b_app_uu",
        "b_avg_impressions",
        "a_followers",
        "a_avg_impressions",
        "bookmark_rate_reference",
    },
}


def check_cert_url_style(value: object) -> None:
    """未知の方式を、黙って別の URL に読み替えずに拒否する。"""
    if value not in CERT_URL_STYLES:
        raise ValueError(
            f"display.cert_url_style は {' / '.join(CERT_URL_STYLES)} で指定してください"
        )


@dataclass(frozen=True)
class Config:
    apps: dict[str, str] = field(
        default_factory=lambda: {
            "fe": "https://fe-study.ykanekoo.workers.dev",
            "ap": "https://ap-study.ykanekoo.workers.dev",
            "jstqb": "https://jstqb-study.ykanekoo.workers.dev",
        }
    )
    utm_source: str = "x"
    utm_medium: str = "social"
    utm_campaign: str = "daily_question"
    hashtags: dict[str, tuple[str, ...]] = field(
        default_factory=lambda: {
            "fe": ("#基本情報技術者試験", "#1日1問"),
            "ap": ("#応用情報技術者試験", "#1日1問"),
            "jstqb": ("#JSTQB", "#1日1問"),
        }
    )
    app_label: str = "自作の学習アプリ"
    ai_label: str = "※問題はAIの支援で作成し、人手で検証しています"
    original_label: str = "IPA/JSTQBとは無関係のオリジナル問題です"
    answer_hint: str = "答えはリプ欄/明日"
    sponsored: bool = False
    cert_url_style: str = "ssr"
    rss_url: str = "https://y-kanekoo.github.io/qa-radar/feed.xml"
    ai_radar_url: str = "https://y-kanekoo.github.io/ai-radar/"
    ai_radar_campaign: str = "ai_radar_weekly"
    b_app_uu: int = 200
    b_avg_impressions: int = 300
    a_followers: int = 150
    a_avg_impressions: int = 300
    bookmark_rate_reference: float = 0.01

    def __post_init__(self) -> None:
        check_cert_url_style(self.cert_url_style)


def _reject_unknown(table: dict[str, Any], known: Collection[str], prefix: str = "") -> None:
    unknown = sorted(set(table) - set(known))
    if unknown:
        names = "、".join(f"{prefix}{key}" for key in unknown)
        raise ValueError(f"設定に未知のキーがあります: {names}")


def _table(
    parent: dict[str, Any], name: str, known: Collection[str], prefix: str = ""
) -> dict[str, Any]:
    """テーブルを取り出し、綴りや置き場所を誤ったキーが黙って無視されるのを防ぐ。"""
    value = parent.get(name, {})
    if not isinstance(value, dict):
        raise ValueError(f"設定の {prefix}{name} はテーブルで指定してください")
    _reject_unknown(value, known, f"{prefix}{name}.")
    return value


def _check_values(tables: dict[str, dict[str, Any]]) -> None:
    """値の型の誤りを、利用時の例外ではなく読み込み時のエラーにする。"""
    for section, table in tables.items():
        for key, value in table.items():
            name = f"{section}.{key}"
            if name == "display.sponsored":
                if not isinstance(value, bool):
                    raise ValueError(f"{name} は true / false で指定してください")
            elif section == "display.hashtags":
                if not isinstance(value, list) or not all(isinstance(tag, str) for tag in value):
                    raise ValueError(f"{name} は文字列の配列で指定してください")
            elif section == "metrics":
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError(f"{name} は数値で指定してください")
            elif name != "display.hashtags" and not isinstance(value, str):
                raise ValueError(f"{name} は文字列で指定してください")
            # 型の検査を素通りさせないよう、上の分岐には混ぜない。
            if name == "display.cert_url_style":
                check_cert_url_style(value)


def load_config(path: Path | None = None) -> Config:
    """設定を読み込む。省略時だけ、既定の config.toml がなければ既定値を使う。"""
    if path is None:
        path = DEFAULT_CONFIG_PATH
        # リンク切れは「未作成」ではなく設定ミスなので、既定値に落とさない。
        if not path.exists() and not path.is_symlink():
            return Config()
    if not path.exists():
        # 明示したファイルの打ち間違いで、広告設定が黙って既定値に落ちるのを防ぐ。
        raise ValueError(f"設定ファイルが見つかりません: {path}")
    with path.open("rb") as stream:
        raw = tomllib.load(stream)
    default = Config()
    sections: dict[str, Collection[str]] = {"apps": default.apps, **SECTION_KEYS}
    _reject_unknown(raw, sections)
    tables = {name: _table(raw, name, known) for name, known in sections.items()}
    apps = tables["apps"]
    utm = tables["utm"]
    display = tables["display"]
    qa = tables["qa"]
    ai_radar = tables["ai_radar"]
    metrics = tables["metrics"]
    hashtags = _table(display, "hashtags", default.hashtags, "display.")
    _check_values({**tables, "display.hashtags": hashtags})
    return Config(
        apps={**default.apps, **apps},
        utm_source=utm.get("source", default.utm_source),
        utm_medium=utm.get("medium", default.utm_medium),
        utm_campaign=utm.get("campaign", default.utm_campaign),
        hashtags={exam: tuple(hashtags.get(exam, tags)) for exam, tags in default.hashtags.items()},
        app_label=display.get("app_label", default.app_label),
        ai_label=display.get("ai_label", default.ai_label),
        original_label=display.get("original_label", default.original_label),
        answer_hint=display.get("answer_hint", default.answer_hint),
        sponsored=display.get("sponsored", default.sponsored),
        cert_url_style=display.get("cert_url_style", default.cert_url_style),
        rss_url=qa.get("rss_url", default.rss_url),
        ai_radar_url=ai_radar.get("site_url", default.ai_radar_url),
        ai_radar_campaign=ai_radar.get("campaign", default.ai_radar_campaign),
        b_app_uu=metrics.get("b_app_uu", default.b_app_uu),
        b_avg_impressions=metrics.get("b_avg_impressions", default.b_avg_impressions),
        a_followers=metrics.get("a_followers", default.a_followers),
        a_avg_impressions=metrics.get("a_avg_impressions", default.a_avg_impressions),
        bookmark_rate_reference=metrics.get(
            "bookmark_rate_reference", default.bookmark_rate_reference
        ),
    )
