"""Phase 2 セキュリティ・X 文字数・整合性・CLI 強化の回帰テスト（G1..G11 / D1..D4 / N1..N6）。"""

from __future__ import annotations

import errno
import http.client
import json
import os
import socket
import sqlite3
import stat
import sys
import threading
import time
from datetime import UTC, date, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import cast

import pytest

from sns_draft_queue import feeds, metrics, notify, publish, qa, queue
from sns_draft_queue.ai_hub import make_hub_draft, read_radar
from sns_draft_queue.cert import _build_question_url, _read_code, make_daily
from sns_draft_queue.cli import _resolve_queue_dir, main, parser
from sns_draft_queue.compliance import has_disclosure
from sns_draft_queue.config import Config
from sns_draft_queue.xtext import (
    LIMIT,
    cert_weighted_length,
    pack_blocks,
    split_text,
    tokenize,
    weighted_length,
)

FIXTURES = Path(__file__).parent / "fixtures"
QA_FEED = FIXTURES / "qa-feed.xml"
AI_RADAR_FEED = FIXTURES / "ai-radar-feed.xml"
CERT_FIXTURE = FIXTURES / "cert-study"
REPO_ROOT = Path(__file__).parents[1]
OLD_HEADER = "date,plan,post_id,impressions,app_uu,followers,bookmarks,note"


def _resolve_to(*addresses: str) -> object:
    def resolve(host: str, port: object, type: int = 0) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, type, 6, "", (address, port or 443)) for address in addresses]

    return resolve


def _run_cli(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["sns-queue", *args])
    return main()


def _make_cert_from_question(tmp_path: Path, question: queue.Draft) -> queue.Draft:
    root = tmp_path / "source/content/fe"
    (root / "questions").mkdir(parents=True, exist_ok=True)
    (root / "exam.json").write_text('{"shortName":"FE"}', encoding="utf-8")
    (root / "questions/q.json").write_text(
        json.dumps([question], ensure_ascii=False), encoding="utf-8"
    )
    return make_daily(tmp_path / "source", "fe", date(2026, 11, 1), tmp_path / "queue", Config())


# --- G1 / D2 / N1 / N2 / N5#1-2: X 文字数・URL境界・書記素・ReDoS ----------

_U = "https://example.org/a"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"{_U}！すごい", 31),
        (f"{_U}…続き", 29),
        (f"{_U}😀最高", 29),
        (f"{_U}한국어", 29),
        (f"{_U}｢ｶﾅ｣", 31),
        (f"{_U}%", 24),
        (f'{_U}"b', 25),
        ("https://例え.jp/パス", 27),
        ("詳細（https://example.org/a）です。", 37),
        ("https://example.org/a、https://example.org/b", 48),
        ("HTTPS://EXAMPLE.ORG/long/path/very/long", 23),
        ("https://example.orgです", 27),
        ("See (https://example.org/a).", 30),
        ("https://en.wikipedia.org/wiki/Foo_(bar)", 23),
        ("https://example.org/a)", 24),
        ("https://example.org/a_(b))", 24),
        ("https://example.org/a()", 25),
        ("https://example.org/a_(b.", 26),
        ("https://example.org/a[b]", 24),
        ("https://example.org/a?x=1&", 23),
        ("See https://example.org.", 28),
        ("ｱｱｱ", 6),
        ("₩", 2),
        ("DMM.com", 7),
    ],
)
def test_g1_default_weighted_length_fixed_expectations(text: str, expected: int) -> None:
    assert weighted_length(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("x.read()", 25),
        ("t.ID", 23),
        ("ON t.ID=a.担当者ID", 37),
        ("GROUP BY t.ID ORDER BY t.ID;", 66),
        ("SELECT s.name_kana, s.id_no FROM s", 70),
        ("{key:obj.name}", 29),
        ("解説:t.ID", 28),
        ("foo" + "@" + "bar.com", 11),
        ("a_b.com", 7),
        ("-a.com", 6),
        ("1.0", 3),
        ("x.read.write", 29),
        ("x.id.foo", 23),
        ("sub.example.com/very/long/path", 30),
        ("DMM.com", 23),
    ],
)
def test_g1_n1_n2_cert_weighted_length_and_monotonicity(text: str, expected: int) -> None:
    got = cert_weighted_length(text)
    assert got == expected
    assert got >= weighted_length(text)


def test_n5_scheme_url_resolved_before_bare_domain() -> None:
    sample = "x.com/https://example.org/a"
    assert weighted_length(sample) == 29
    assert cert_weighted_length(sample) >= weighted_length(sample)
    assert cert_weighted_length(sample) == 46


def test_n5_split_text_keeps_cert_bare_domains_atomic() -> None:
    text = "あ" * 130 + " t.ID " + "い" * 20
    chunks = split_text(text, LIMIT, measure=cert_weighted_length)
    assert "".join(chunks) == text
    assert any("t.ID" in chunk for chunk in chunks)
    assert all(cert_weighted_length(chunk) <= LIMIT for chunk in chunks)


def test_g1_cert_overflow_fixtures_repack_within_limit(tmp_path: Path) -> None:
    fe_like: queue.Draft = {
        "id": "fe-b-0133-sim",
        "topic": "algo",
        "type": "mcq",
        "status": "verified",
        "origin": "original",
        "question": "次の処理を実行したときの出力はどれか。",
        "code": "\n".join(
            [
                "○関数 run()",
                "  整数型: a ← x.read()",
                "  // " + "補足説明を詳しく記述する行。" * 8,
                "  return a",
            ]
        ),
        "choices": ["ア", "イ", "ウ", "エ"],
        "answer": 0,
        "choiceNotes": ["正", "誤", "誤", "誤"],
        "explanation": "x.read() が呼ばれる。",
    }
    ap_like: queue.Draft = {
        "id": "ap-b-0116-sim",
        "topic": "sql",
        "type": "mcq",
        "status": "verified",
        "origin": "original",
        "question": "次の SQL と同じ結果を得るものはどれか。",
        "code": "\n".join(
            [
                "SELECT t.ID, a.名称",
                "FROM 取引 t JOIN 担当 a ON t.ID = a.担当者ID",
                "GROUP BY t.ID ORDER BY t.ID;",
                "-- " + "補足条件を長めに書いたコメント。" * 5,
            ]
        ),
        "choices": ["ア", "イ", "ウ", "エ"],
        "answer": 0,
        "choiceNotes": ["正", "誤", "誤", "誤"],
        "explanation": "t.ID で集約する。",
    }
    for index, fixture in enumerate((fe_like, ap_like)):
        draft = _make_cert_from_question(tmp_path / f"q{index}", fixture)
        all_posts = cast(list[str], draft["posts"]) + cast(list[str], draft["answer_posts"])
        assert all(cert_weighted_length(post) <= LIMIT for post in all_posts)
        assert all(weighted_length(post) <= LIMIT for post in all_posts)


def test_g1_graphemes_and_compliance_idn_fragment() -> None:
    sample = "か\u3099👨‍💻🇯🇵👩🏽‍💻1\ufe0f\u20e3\r\n"
    assert tokenize(sample) == ["か\u3099", "👨‍💻", "🇯🇵", "👩🏽‍💻", "1\ufe0f\u20e3", "\r\n"]
    # split_text でも書記素クラスタを途中で割らない。
    repeated = "👨‍💻" * 40
    parts = split_text(repeated, 60)
    assert "".join(parts) == repeated
    assert all("\u200d" != part[0] and "\u200d" != part[-1] for part in parts)
    # qa.article_post でもタイトルの省略時に書記素を壊さない。
    article = qa.Article(
        "g1",
        "か\u3099" * 60 + "👨‍💻" * 60,
        "https://example.org/a",
        "Source",
        datetime(2026, 11, 1, 12, tzinfo=qa.JST),
    )
    post = qa.article_post(article)
    assert weighted_length(post) <= LIMIT
    title_part = post.splitlines()[0].removesuffix("…")
    assert not title_part.endswith("\u200d")
    assert not title_part.endswith("か")
    # compliance は IDN URL 内の #PR を広告表記と誤認しない。
    assert has_disclosure("https://例え.jp/#PR") is False


@pytest.mark.parametrize(
    "payload",
    [
        "https://example.org/" + "(" * 50,
        "https://example.org/" + "(a" * 50,
        "." * 5000,
        "a-" * 10000,
        "a.not/:b.not/:" * 1000,
    ],
)
def test_g1_n2_redos_inputs_complete_in_linear_time(payload: str) -> None:
    start = time.perf_counter()
    weighted_length(payload)
    cert_weighted_length(payload)
    elapsed_ms = (time.perf_counter() - start) * 1000
    assert elapsed_ms < 200


# --- G2: cert 限定スコープと非 cert 互換性 ---------------------------------


def test_g2_bare_domains_do_not_affect_default_or_ai_hub() -> None:
    assert weighted_length("DMM.com") == 7
    assert cert_weighted_length("DMM.com") == 23
    # 270 ASCII 相当（DMM.com を7文字として数えれば1投稿に収まり、23文字なら2投稿に割れる）。
    body = "DMM.com " + "a" * 260
    assert weighted_length(body) == 268
    assert cert_weighted_length(body) == 284
    draft = make_hub_draft({"id": "hub-1", "text": body}, date(2026, 11, 1), Config())
    assert len(cast(list[str], draft["posts"])) == 1


# --- G3: SSRF 許可リスト ----------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "169.254.169.254",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "::",
        "fe80::1",
        "fe80::1%lo0",
        "fc00::1",
        "fd00::1",
        "ff02::1",
        "::127.0.0.1",
        "::10.0.0.1",
        "::ffff:0:127.0.0.1",
        "::ffff:127.0.0.1",
        "fec0::1",
        "5f00::1",
        "64:ff9b::127.0.0.1",
        "64:ff9b::169.254.169.254",
        "64:ff9b:1::127.0.0.1",
        "2002:7f00:1::",
        "2001:0:5db8:d70e::a247:28f1",
        "2001:db8::1",
    ],
)
def test_g3_ssrf_rejects_non_public_addresses(address: str) -> None:
    assert feeds._is_public(address) is False


@pytest.mark.parametrize(
    "address",
    [
        "93.184.215.14",
        "2606:2800:220:1:248:1893:25c8:1946",
        "64:ff9b::93.184.215.14",
        "::ffff:93.184.215.14",
    ],
)
def test_g3_ssrf_allows_public_addresses(address: str) -> None:
    assert feeds._is_public(address) is True


# --- D1 / F1 / G8 / N3 / N5#5: qa RSS & SQLite 統一と例外封じ込め -----------


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_d1_qa_read_rss_rejects_dtd_oversized_malformed_and_bad_links(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    encoding: str,
) -> None:
    def fail_urlopen(*args: object, **kwargs: object) -> None:
        raise AssertionError("legacy urllib.request.urlopen must not be called")

    monkeypatch.setattr("urllib.request.urlopen", fail_urlopen)

    dtd_feed = tmp_path / f"dtd-{encoding}.xml"
    xml = f'<?xml version="1.0" encoding="{encoding}"?><!DOCTYPE rss><rss><channel/></rss>'
    dtd_feed.write_bytes(xml.encode(encoding))
    with pytest.raises(ValueError, match="DTD"):
        qa.read_rss(str(dtd_feed))

    broken = tmp_path / "broken.xml"
    broken.write_text("<rss>", encoding="utf-8")
    with pytest.raises(ValueError, match="RSS として"):
        qa.read_rss(str(broken))

    content = QA_FEED.read_bytes()
    monkeypatch.setattr(feeds, "MAX_FEED_BYTES", len(content) - 1)
    with pytest.raises(ValueError, match="上限"):
        qa.read_rss(str(QA_FEED))
    monkeypatch.setattr(feeds, "MAX_FEED_BYTES", 5 * 1024 * 1024)

    # 危険なリンクは警告して除外し、生 URL を stderr に出さない。
    bad_url = "javascript:alert(1)"
    bad_feed = tmp_path / "bad-link.xml"
    text = QA_FEED.read_text(encoding="utf-8")
    assert "https://example.org/1" in text
    bad_feed.write_text(text.replace("https://example.org/1", bad_url), encoding="utf-8")
    articles = qa.read_rss(str(bad_feed))
    assert len(articles) == 3
    err = capsys.readouterr().err
    assert "記事を除外" in err
    assert bad_url not in err

    # プライベート IP 解決は通信前に拒否。
    monkeypatch.setattr("socket.getaddrinfo", _resolve_to("169.254.169.254"))
    with pytest.raises(ValueError, match="内部ネットワーク"):
        qa.read_rss("https://example.org/feed.xml")

    # ai_hub.read_radar も同一の保護経路を使う。
    with pytest.raises(ValueError, match="内部ネットワーク"):
        read_radar("https://example.org/feed.xml")


def test_d1_make_weekly_rejects_bad_rss_url() -> None:
    articles = qa.read_rss(str(QA_FEED))
    with pytest.raises(ValueError, match="qa.rss_url"):
        qa.make_weekly(articles, date(2026, 11, 1), 5, Config(rss_url="javascript:alert(1)"))


def test_g8_qa_pubdate_and_select_weekly_9999_overflow() -> None:
    xml = (
        b"<rss><channel><item><guid>g</guid><title>T</title>"
        b"<link>https://example.org/1</link>"
        b"<pubDate>Fri, 31 Dec 9999 23:59:59 +0000</pubDate>"
        b"</item></channel></rss>"
    )
    with pytest.raises(ValueError, match="pubDate"):
        qa.parse_rss(xml)
    article = qa.Article(
        "g",
        "T",
        "https://example.org/1",
        "S",
        datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC),
    )
    with pytest.raises(ValueError, match="日時が不正"):
        qa.select_weekly([article], date(2026, 11, 1), 5)


def test_d1_qa_read_rss_rejects_redirect_to_private_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    real_is_public = feeds._is_public
    monkeypatch.setattr(feeds, "_is_public", lambda ip: ip == "127.0.0.1" or real_is_public(ip))
    monkeypatch.setenv("no_proxy", "*")
    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(ValueError, match="内部ネットワーク"):
            qa.read_rss(f"http://127.0.0.1:{server.server_port}/feed.xml")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize(
    "bad_value",
    [True, False, None, float("inf"), float("-inf"), float("nan"), 10**20, "not-a-number"],
)
def test_n3_parse_timestamp_rejects_bool_and_invalid_values(bad_value: object) -> None:
    with pytest.raises(ValueError, match="published_at"):
        qa._parse_timestamp(bad_value)


def test_n3_parse_timestamp_accepts_valid_values() -> None:
    ts = int(datetime(2026, 10, 31, 12, 0, tzinfo=qa.JST).timestamp())
    assert qa._parse_timestamp(ts).date() == date(2026, 10, 31)
    assert qa._parse_timestamp(float(ts)).date() == date(2026, 10, 31)
    assert qa._parse_timestamp(str(ts)).date() == date(2026, 10, 31)


def _create_qa_db(path: Path, rows: list[tuple[object, ...]]) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE sources (id INTEGER, name TEXT, language TEXT)")
        connection.execute(
            "CREATE TABLE articles "
            "(guid TEXT, title TEXT, url TEXT, source_id INTEGER, published_at, tags_json)"
        )
        connection.execute("INSERT INTO sources VALUES (1, 'QA Japan', 'ja')")
        for row in rows:
            connection.execute("INSERT INTO articles VALUES (?, ?, ?, ?, ?, ?)", row)


def test_g8_n5_read_db_uri_injection_corrupt_timestamps_tags_and_bad_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    # URI インジェクションでファイルを作成させない。
    with pytest.raises(ValueError, match="見つかりません"):
        qa.read_db(Path("made.db?mode=rwc&x="))
    assert not (tmp_path / "made.db").exists()

    # 壊れた DB ファイル。
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database")
    with pytest.raises(ValueError, match="SQLite"):
        qa.read_db(corrupt)

    # NULL / inf の published_at。
    for name, ts_expr in (("null", "NULL"), ("inf", "9e999")):
        db = tmp_path / f"{name}.db"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE sources (id INTEGER, name TEXT, language TEXT)")
            conn.execute(
                "CREATE TABLE articles "
                "(guid TEXT, title TEXT, url TEXT, source_id INTEGER, published_at, tags_json TEXT)"
            )
            conn.execute("INSERT INTO sources VALUES (1, 'S', 'ja')")
            conn.execute(
                f"INSERT INTO articles VALUES ('g', 'T', 'https://example.org/1', 1, {ts_expr}, '[]')"
            )
        with pytest.raises(ValueError, match="published_at"):
            qa.read_db(db)

    # 不正な tags_json。
    valid_ts = int(datetime(2026, 10, 31, 12, tzinfo=qa.JST).timestamp())
    for idx, bad_tags in enumerate(["{", "{}", "[1]", None]):
        db = tmp_path / f"tags-{idx}.db"
        _create_qa_db(db, [("g", "T", "https://example.org/1", 1, valid_ts, bad_tags)])
        with pytest.raises(ValueError, match="tags_json"):
            qa.read_db(db)

    # N5#5: 不正リンクは read_rss と同様に警告して除外し、生 URL を出力しない。
    db = tmp_path / "mixed-links.db"
    bad_url = "https://user:pass@example.org/secret"
    _create_qa_db(
        db,
        [
            ("bad1", "危険1", "javascript:alert(1)", 1, valid_ts, '["qa"]'),
            ("bad2", "危険2", bad_url, 1, valid_ts, '["qa"]'),
            ("ok1", "正常", "https://example.org/ok", 1, valid_ts, '["qa"]'),
        ],
    )
    articles = qa.read_db(db)
    assert [article.guid for article in articles] == ["ok1"]
    err = capsys.readouterr().err
    assert err.count("記事を除外") == 2
    assert "javascript:alert(1)" not in err
    assert bad_url not in err


# --- G4 / D3: mark-posted URL の厳密検証 ------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://x.com:8443/a/status/1",
        "https://x.com:443/a/status/1",
        "https://x.com:/a/status/1",
        "https://twitter.com:8443/a/status/1",
        "https://www.x.com/a/status/1",
        "https://mobile.x.com/a/status/1",
        "https://user:pass" + "@x.com/a/status/1",
        "https://x.com/user:pass" + "@evil.com/status/1",
        "https://x.com/",
        "https://x.com/user",
        "http://x.com/a/status/1",
        "https://x.com/a/status/1\n",
        "https://x.com/a/status/1 ",
        "https://x.com/a/status/1/photo/5",
    ],
)
def test_g4_rejects_invalid_post_urls(tmp_path: Path, bad_url: str) -> None:
    with pytest.raises(ValueError, match="投稿URL"):
        queue.validate_post_url(bad_url)
    draft = queue.create_draft("cert", "2026-11-01", "u", ["投稿"], {})
    queue.save_new(tmp_path, draft)
    queue.transition(tmp_path, str(draft["id"]), "approved")
    with pytest.raises(ValueError, match="投稿URL"):
        queue.transition(tmp_path, str(draft["id"]), "posted", url=bad_url)


@pytest.mark.parametrize(
    "good_url",
    [
        "https://x.com/example/status/123",
        "https://X.COM/user_1/status/999",
        "https://twitter.com/i/status/1234567890",
        "https://x.com/i/web/status/1234567890?s=20#frag",
        "https://x.com/user/status/42/photo/1",
        "https://x.com/user/status/42/video/4/",
    ],
)
def test_g4_accepts_valid_post_urls(good_url: str) -> None:
    assert queue.validate_post_url(good_url) == good_url


# --- G5: Discord Webhook 安全性・末尾改行互換 -------------------------------


def test_g5_webhook_trailing_newline_and_no_url_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = queue.create_draft("cert", "2026-11-01", "wh", ["投稿"], {})
    seen_urls: list[str] = []

    class OkResponse:
        def __enter__(self) -> OkResponse:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def ok_urlopen(request: object, timeout: int) -> OkResponse:
        seen_urls.append(getattr(request, "full_url", ""))
        return OkResponse()

    monkeypatch.setattr("urllib.request.urlopen", ok_urlopen)
    notify.notify(draft, "https://secret.invalid/hook\n", tmp_path)
    assert seen_urls == ["https://secret.invalid/hook"]

    for bad_hook in (
        "https://secret.invalid/a b",
        "https://",
        "https://user:pass" + "@secret.invalid/hook",
        "   \n",
    ):
        with pytest.raises(ValueError) as error:
            notify.notify(draft, bad_hook, tmp_path)
        assert "secret.invalid" not in str(error.value)
        assert "secret.invalid" not in capsys.readouterr().err

    def raise_invalid_url(request: object, timeout: int) -> None:
        raise http.client.InvalidURL("URL has bad chars: https://secret.invalid/tok123")

    monkeypatch.setattr("urllib.request.urlopen", raise_invalid_url)
    with pytest.raises(ValueError) as error:
        notify.notify(draft, "https://secret.invalid/tok123", tmp_path)
    assert "secret.invalid" not in str(error.value)
    assert "tok123" not in str(error.value)
    assert "secret.invalid" not in capsys.readouterr().err


# --- G6 / N5#3: 原子的書き込み・権限・シンボリックリンク・save_new 保護 -----


def test_g6_n5_atomic_writes_unique_tmp_permissions_and_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "data.json"
    target.write_bytes(b"original\n")
    target.chmod(0o600)

    # 既存の .tmp 残骸があっても固有の一時ファイル名で復旧・書き込みできる（N5#3）。
    stale_tmp = tmp_path / ".data.json.tmp"
    stale_tmp.write_bytes(b"stale")
    queue.write_atomic(target, b"updated\n")
    assert target.read_bytes() == b"updated\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    stale_tmp.unlink()

    # os.replace 失敗時は元ファイル無傷かつ .tmp 残留なし。
    with monkeypatch.context() as patch:
        patch.setattr("os.replace", lambda src, dst: (_ for _ in ()).throw(OSError("replace fail")))
        with pytest.raises(OSError, match="replace fail"):
            queue.write_atomic(target, b"corrupt\n")
    assert target.read_bytes() == b"updated\n"
    assert [p.name for p in tmp_path.iterdir()] == ["data.json"]

    # 有効・リンク切れシンボリックリンクはすべて拒否し、リンク先を汚さない。
    real_file = tmp_path / "real.txt"
    real_file.write_text("keep", encoding="utf-8")
    valid_link = tmp_path / "valid.json"
    valid_link.symlink_to(real_file)
    dangling_link = tmp_path / "dangling.json"
    dangling_link.symlink_to(tmp_path / "missing.txt")
    for link in (valid_link, dangling_link):
        with pytest.raises(ValueError, match="シンボリックリンク"):
            queue.write_atomic(link, b"overwrite")
    assert real_file.read_text(encoding="utf-8") == "keep"
    assert not (tmp_path / "missing.txt").exists()

    # publish / notify / metrics もシンボリックリンク出力を拒否。
    qdir = tmp_path / "q"
    draft = queue.create_draft("cert", "2026-11-01", "sym", ["投稿"], {})
    queue.save_new(qdir, draft)
    draft_id = str(draft["id"])
    approved = queue.transition(qdir, draft_id, "approved")
    out_x = tmp_path / "out_x"
    out_x.mkdir()
    (out_x / f"{draft_id}.md").symlink_to(real_file)
    with pytest.raises(ValueError, match="シンボリックリンク"):
        publish.publish(approved, out_x)
    assert real_file.read_text(encoding="utf-8") == "keep"

    sym_csv = tmp_path / "metrics_link.csv"
    sym_csv.symlink_to(real_file)
    with pytest.raises(ValueError, match="シンボリックリンク"):
        metrics.add(sym_csv, {"date": "2026-11-01", "plan": "B", "impressions": "10"})
    assert real_file.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize(
    "link_errno",
    [None, errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM, errno.EXDEV],
)
def test_g6_save_new_uniform_umask_and_collision_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link_errno: int | None
) -> None:
    qdir = tmp_path / "queue"
    draft = queue.create_draft("cert", "2026-11-01", "u", ["投稿"], {})
    draft_id = str(draft["id"])

    old_umask = os.umask(0o022)
    try:
        if link_errno is not None:

            def unsupported_link(src: object, dst: object) -> None:
                raise OSError(link_errno, "unsupported")

            monkeypatch.setattr("os.link", unsupported_link)

        saved = queue.save_new(qdir, draft)
        assert stat.S_IMODE(saved.stat().st_mode) == 0o644
        assert [p.name for p in qdir.iterdir()] == [f"{draft_id}.json"]

        # 既存承認済み下書きに対する衝突で絶対に削除しない（P2-12）。
        queue.transition(qdir, draft_id, "approved")
        with pytest.raises(ValueError, match="既に存在"):
            queue.save_new(qdir, draft)
        assert queue.load(qdir, draft_id)["status"] == "approved"
    finally:
        os.umask(old_umask)


def test_g6_save_new_fallback_unlinks_only_self_created_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    qdir = tmp_path / "queue"
    draft = queue.create_draft("cert", "2026-11-01", "partial", ["投稿"], {})

    def unsupported_link(src: object, dst: object) -> None:
        raise OSError(errno.EOPNOTSUPP, "unsupported")

    monkeypatch.setattr("os.link", unsupported_link)
    # _write_temp の fsync は通し、fallback の fsync だけ失敗させる。
    calls = 0
    real_fsync = os.fsync

    def fail_second_fsync(fd: int) -> None:
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise OSError("disk full")
        real_fsync(fd)

    monkeypatch.setattr("os.fsync", fail_second_fsync)
    with pytest.raises(OSError, match="disk full"):
        queue.save_new(qdir, draft)
    assert list(qdir.iterdir()) == []


# --- G7 / N5#4: edit() の競合検出とエディタ異常処理 -------------------------


def test_g7_n5_edit_aborts_on_concurrent_posted_edit_delete_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def make_draft_dir(name: str) -> tuple[Path, str]:
        qdir = tmp_path / name
        draft = queue.create_draft("qa", "2026-11-01", name, ["元文"], {})
        queue.save_new(qdir, draft)
        return qdir, str(draft["id"])

    # 1. 編集中に approved → posted へ遷移された場合。
    qdir, draft_id = make_draft_dir("posted_race")
    post_url = "https://x.com/example/status/987654"
    script = tmp_path / "race_posted.py"
    script.write_text(
        "import json, pathlib, sys\n"
        "from sns_draft_queue.queue import transition\n"
        f"qdir = pathlib.Path({str(qdir)!r})\n"
        f"transition(qdir, {draft_id!r}, 'approved')\n"
        f"transition(qdir, {draft_id!r}, 'posted', url={post_url!r})\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps(['編集後']), encoding='utf-8')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EDITOR", f"{sys.executable} {script}")
    with pytest.raises(ValueError, match="変更されたため保存を中止"):
        queue.edit(qdir, draft_id)
    after = queue.load(qdir, draft_id)
    assert after["status"] == "posted"
    assert after["post_url"] == post_url

    # 2. 編集中に別端末で内容変更。
    qdir2, draft_id2 = make_draft_dir("content_race")
    draft_file2 = qdir2 / f"{draft_id2}.json"
    script2 = tmp_path / "race_edit.py"
    script2.write_text(
        "import json, pathlib, sys\n"
        f"f = pathlib.Path({str(draft_file2)!r})\n"
        "d = json.loads(f.read_text(encoding='utf-8'))\n"
        "d['posts'] = ['別端末の更新']\n"
        "f.write_text(json.dumps(d, ensure_ascii=False), encoding='utf-8')\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps(['自分の更新']), encoding='utf-8')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EDITOR", f"{sys.executable} {script2}")
    with pytest.raises(ValueError, match="変更されたため保存を中止"):
        queue.edit(qdir2, draft_id2)
    assert queue.load(qdir2, draft_id2)["posts"] == ["別端末の更新"]

    # 3. 編集中にファイル削除。
    qdir3, draft_id3 = make_draft_dir("delete_race")
    draft_file3 = qdir3 / f"{draft_id3}.json"
    script3 = tmp_path / "race_del.py"
    script3.write_text(
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(draft_file3)!r}).unlink()\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps(['編集']), encoding='utf-8')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EDITOR", f"{sys.executable} {script3}")
    with pytest.raises(ValueError, match="変更されたため保存を中止"):
        queue.edit(qdir3, draft_id3)
    assert not draft_file3.exists()

    # 4. 編集中にシンボリックリンクへ差し替え。
    qdir4, draft_id4 = make_draft_dir("symlink_race")
    draft_file4 = qdir4 / f"{draft_id4}.json"
    outside = tmp_path / "outside.json"
    outside.write_text(draft_file4.read_text(encoding="utf-8"), encoding="utf-8")
    script4 = tmp_path / "race_sym.py"
    script4.write_text(
        "import json, pathlib, sys\n"
        f"f = pathlib.Path({str(draft_file4)!r})\n"
        "f.unlink()\n"
        f"f.symlink_to({str(outside)!r})\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps(['編集']), encoding='utf-8')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EDITOR", f"{sys.executable} {script4}")
    with pytest.raises(ValueError, match="変更されたため保存を中止"):
        queue.edit(qdir4, draft_id4)
    assert json.loads(outside.read_text(encoding="utf-8"))["posts"] == ["元文"]


def test_g7_edit_editor_errors_and_corrupt_history_checked_pre_editor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    qdir = tmp_path / "queue"
    draft = queue.create_draft("qa", "2026-11-01", "ed", ["元文"], {})
    queue.save_new(qdir, draft)
    draft_id = str(draft["id"])

    monkeypatch.setenv("EDITOR", "   ")
    with pytest.raises(ValueError, match="EDITOR が空"):
        queue.edit(qdir, draft_id)

    monkeypatch.setenv("EDITOR", 'vi "unclosed')
    with pytest.raises(ValueError, match="EDITOR の書式"):
        queue.edit(qdir, draft_id)

    monkeypatch.setenv("EDITOR", "false")
    with pytest.raises(ValueError, match="異常終了"):
        queue.edit(qdir, draft_id)

    bad_json_editor = tmp_path / "bad_json.py"
    bad_json_editor.write_text(
        "import pathlib, sys\npathlib.Path(sys.argv[1]).write_text('{bad', encoding='utf-8')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EDITOR", f"{sys.executable} {bad_json_editor}")
    with pytest.raises(ValueError, match="JSON として読み取れません"):
        queue.edit(qdir, draft_id)

    # 壊れた history はエディタを起動する前に検出する。
    marker = tmp_path / "editor_ran"
    marker_editor = tmp_path / "marker.py"
    marker_editor.write_text(
        f"import pathlib\npathlib.Path({str(marker)!r}).write_text('ran')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EDITOR", f"{sys.executable} {marker_editor}")
    corrupted = queue.load(qdir, draft_id)
    corrupted["history"] = "not-a-list"
    queue.save(qdir, corrupted)
    with pytest.raises(ValueError, match="history"):
        queue.edit(qdir, draft_id)
    assert not marker.exists()


def test_n5_edit_parses_exact_before_bytes_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N5#4: edit() は load() と別読みせず、エディタ前の単一スナップショットから復元する。"""
    qdir = tmp_path / "queue"
    draft = queue.create_draft("qa", "2026-11-01", "snap", ["元文"], {})
    queue.save_new(qdir, draft)
    draft_id = str(draft["id"])

    def fail_load(*args: object, **kwargs: object) -> None:
        raise AssertionError("edit() must parse from before_bytes snapshot instead of load()")

    monkeypatch.setattr(queue, "load", fail_load)
    editor = tmp_path / "ed.py"
    editor.write_text(
        "import json, pathlib, sys\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps(['更新後']), encoding='utf-8')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EDITOR", f"{sys.executable} {editor}")
    updated = queue.edit(qdir, draft_id)
    assert updated["posts"] == ["更新後"]


# --- G8 / N4: metrics.csv & cert.py の fail-closed --------------------------


def test_g8_n4_metrics_csv_bom_blank_header_unclosed_quote_and_missing_newline(
    tmp_path: Path,
) -> None:
    # 1. UTF-8 BOM（拡張なし・拡張ありの両方で行保持かつ date 列重複なし）。
    bom_csv = tmp_path / "bom.csv"
    bom_csv.write_bytes(f"\ufeff{OLD_HEADER}\r\n2026-11-01,B,p1,300,200,,3,旧\r\n".encode())
    metrics.add(bom_csv, {"date": "2026-11-02", "plan": "B", "impressions": "320"})
    rows = metrics.read(bom_csv)
    assert [row["date"] for row in rows] == ["2026-11-01", "2026-11-02"]
    assert metrics.read_header(bom_csv).count("date") == 1
    metrics.add(
        bom_csv,
        {"date": "2026-11-03", "plan": "B", "impressions": "350", "link_clicks": "5"},
    )
    rows2 = metrics.read(bom_csv)
    assert [row["date"] for row in rows2] == ["2026-11-01", "2026-11-02", "2026-11-03"]
    assert metrics.read_header(bom_csv).count("date") == 1

    # 2. 先頭空行 / date・plan 欠落見出し。
    for name, body in (
        ("blank_top.csv", f"\n{OLD_HEADER}\n2026-11-01,B,p1,300,200,,3,x\n"),
        ("bad_header.csv", "foo,bar\n1,2\n"),
    ):
        bad = tmp_path / name
        bad.write_text(body, encoding="utf-8")
        with pytest.raises(ValueError, match="見出し"):
            metrics.add(bad, {"date": "2026-11-02", "plan": "B", "impressions": "100"})
        with pytest.raises(ValueError, match="見出し"):
            metrics.read(bad)

    # 3. N4: 複数行 CSV の途中の行・最終行にある閉じ忘れ引用符を追記前に検出。
    unclosed = tmp_path / "unclosed.csv"
    original_bytes = (
        f'{OLD_HEADER}\r\n2026-11-01,B,p1,300,200,,3,ok\r\n2026-11-02,B,p2,300,200,,3,"memo'
    ).encode()
    unclosed.write_bytes(original_bytes)
    with pytest.raises(ValueError, match="読み取れません"):
        metrics.add(unclosed, {"date": "2026-11-03", "plan": "B", "impressions": "100"})
    assert unclosed.read_bytes() == original_bytes
    with pytest.raises(ValueError, match="読み取れません"):
        metrics.read(unclosed)

    # 4. 末尾改行なし（extend_header なし・ありの両方）。
    no_nl_plain = tmp_path / "no_nl_plain.csv"
    no_nl_plain.write_text(f"{OLD_HEADER}\n2026-11-01,B,p1,300,200,,3,旧", encoding="utf-8")
    metrics.add(no_nl_plain, {"date": "2026-11-02", "plan": "B", "impressions": "400"})
    assert [row["date"] for row in metrics.read(no_nl_plain)] == ["2026-11-01", "2026-11-02"]

    no_nl_ext = tmp_path / "no_nl_ext.csv"
    no_nl_ext.write_text(f"{OLD_HEADER}\n2026-11-01,B,p1,300,200,,3,旧", encoding="utf-8")
    metrics.add(
        no_nl_ext, {"date": "2026-11-02", "plan": "B", "impressions": "400", "link_clicks": "10"}
    )
    assert [row["date"] for row in metrics.read(no_nl_ext)] == ["2026-11-01", "2026-11-02"]


def test_g8_cert_code_types_blank_lines_and_question_id_guards() -> None:
    assert _read_code({"code": None}) == ""
    assert _read_code({}) == ""
    assert _read_code({"code": "  \n\t\n        X  Y  Z\nP       3  4  8\n"}) == (
        "        X  Y  Z\nP       3  4  8"
    )
    assert pack_blocks(["  \n\t\n  indented\n    line2\n"]) == ["  indented\n    line2"]
    for bad_code in ([], 0, False, {"a": 1}):
        with pytest.raises(ValueError, match="code は文字列"):
            _read_code({"code": bad_code})
    for bad_id in (".", "..", "", "  ", " .. "):
        with pytest.raises(ValueError, match="不正な問題ID"):
            _build_question_url("https://example.org", "fe", bad_id, Config())


# --- G9: CLI --queue-dir（13サブコマンド × 2位置 + 矛盾 + metrics） ---------

_QUEUE_SUBCOMMANDS: list[list[str]] = [
    ["cert", "daily", "--source", "src"],
    ["qa", "weekly", "--feed", "feed.xml"],
    ["ai-hub", "import", "--input", "hub.json"],
    ["ai-radar", "weekly", "--feed", "radar.xml"],
    ["queue", "list"],
    ["queue", "show", "id1"],
    ["queue", "approve", "id1"],
    ["queue", "reject", "id1", "--reason", "ng"],
    ["queue", "edit", "id1"],
    ["queue", "mark-posted", "id1", "--url", "https://x.com/a/status/1"],
    ["queue", "import", "artifact"],
    ["notify", "id1"],
    ["publish", "id1"],
]


@pytest.mark.parametrize("cmd", _QUEUE_SUBCOMMANDS)
def test_g9_cli_queue_dir_all_13_subcommands_both_positions(cmd: list[str]) -> None:
    cli_parser = parser()
    assert len(_QUEUE_SUBCOMMANDS) == 13
    # 省略時は Path("queue")。
    assert _resolve_queue_dir(cli_parser.parse_args(cmd)) == Path("queue")
    # ルート位置: --queue-dir D <cmd>
    args_root = cli_parser.parse_args(["--queue-dir", "custom_q", *cmd])
    assert _resolve_queue_dir(args_root) == Path("custom_q")
    # サブコマンド位置: <cmd> --queue-dir D
    args_sub = cli_parser.parse_args([*cmd, "--queue-dir", "custom_q"])
    assert _resolve_queue_dir(args_sub) == Path("custom_q")
    # 同一値の二重指定は許容。
    args_same = cli_parser.parse_args(["--queue-dir", "custom_q", *cmd, "--queue-dir", "custom_q"])
    assert _resolve_queue_dir(args_same) == Path("custom_q")
    # 異なる値の二重指定は拒否。
    args_conflict = cli_parser.parse_args(["--queue-dir", "dir_a", *cmd, "--queue-dir", "dir_b"])
    with pytest.raises(ValueError, match="異なるディレクトリ"):
        _resolve_queue_dir(args_conflict)


def test_g9_cli_queue_dir_runtime_and_metrics_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    custom = tmp_path / "alt_queue"

    assert (
        _run_cli(
            monkeypatch,
            "--queue-dir",
            str(custom),
            "cert",
            "daily",
            "--source",
            str(CERT_FIXTURE),
            "--exam",
            "fe",
            "--date",
            "2026-11-01",
        )
        == 0
    )
    assert not (tmp_path / "queue").exists()
    draft_id = next(custom.glob("cert-*.json")).stem

    assert _run_cli(monkeypatch, "queue", "list", "--queue-dir", str(custom)) == 0
    assert draft_id in capsys.readouterr().out
    assert _run_cli(monkeypatch, "--queue-dir", str(custom), "queue", "approve", draft_id) == 0
    assert _run_cli(monkeypatch, "publish", draft_id, "--queue-dir", str(custom)) == 0
    assert (tmp_path / f"outbox/x/{draft_id}.md").is_file()

    # 矛盾指定は終了コード 1。
    assert _run_cli(monkeypatch, "--queue-dir", "a", "queue", "list", "--queue-dir", "b") == 1
    assert "異なるディレクトリ" in capsys.readouterr().err

    # metrics コマンドへの --queue-dir 指定は終了コード 1。
    assert (
        _run_cli(
            monkeypatch,
            "--queue-dir",
            "x",
            "metrics",
            "add",
            "--plan",
            "B",
            "--date",
            "2026-11-01",
            "--impressions",
            "100",
        )
        == 1
    )
    assert "metrics コマンドでは --queue-dir" in capsys.readouterr().err
    assert (
        _run_cli(
            monkeypatch,
            "--queue-dir",
            "x",
            "metrics",
            "judge",
            "--plan",
            "B",
            "--start",
            "2026-11-01",
        )
        == 1
    )
    assert "metrics コマンドでは --queue-dir" in capsys.readouterr().err


# --- G10: Discord UTF-16・URL 保護・空白断片なし分割 ------------------------


def test_g10_discord_splitting_invariants() -> None:
    # 1. 単一の 2100 文字 URL。
    huge_url = "https://example.org/" + "x" * 2080
    parts1 = notify._split_section(huge_url)
    assert "".join(parts1) == huge_url
    assert all(1 <= notify._discord_len(p) <= 2000 and p.strip() for p in parts1)

    # 2. 1900 文字 URL + 前後の日本語（URL を割らず可逆）。
    long_url = "https://example.org/" + "p" * 1880
    section2 = "前文" * 100 + long_url + "後文" * 100
    parts2 = notify._split_section(section2)
    assert "".join(parts2) == section2
    assert any(long_url in p for p in parts2)
    assert all(1 <= notify._discord_len(p) <= 2000 and p.strip() for p in parts2)

    # 3. 1200 個の補助面絵文字（2400 UTF-16 単位）。
    emojis = "😀" * 1200
    parts3 = notify._split_section(emojis)
    assert "".join(parts3) == emojis
    assert len(parts3) == 2
    assert all(1 <= notify._discord_len(p) <= 2000 and p.strip() for p in parts3)

    # 4. 2000 単位境界の空白でも空白のみの断片を作らず可逆。
    ws_boundary = "あ" * 2000 + "   "
    parts4 = notify._split_section(ws_boundary)
    assert "".join(parts4) == ws_boundary
    assert all(1 <= notify._discord_len(p) <= 2000 and p.strip() for p in parts4)

    url_1998 = "https://example.org/" + "u" * 1978
    ws_before_url = "a" * 1995 + " " * 10 + url_1998
    parts5 = notify._split_section(ws_before_url)
    assert "".join(parts5) == ws_before_url
    assert any(url_1998 in p for p in parts5)
    assert all(1 <= notify._discord_len(p) <= 2000 and p.strip() for p in parts5)

    # 5. 縮退ケース: 2000 単位 URL 同士に挟まれた空白ギャップは落とすが URL は無傷。
    url_a = "https://example.org/" + "a" * 1980
    url_b = "https://example.org/" + "b" * 1980
    parts6 = notify._split_section(f"{url_a}   {url_b}")
    assert parts6 == [url_a, url_b]
    assert all(1 <= notify._discord_len(p) <= 2000 and p.strip() for p in parts6)

    # 6. payloads() 全体でも UTF-16 <= 2000 かつ非空白を保証。
    draft = queue.create_draft("cert", "2026-11-01", "d10", ["投稿"], {})
    draft["posts"] = [emojis, section2]
    data = notify.payloads(draft)
    assert all(
        1 <= notify._discord_len(str(item["content"])) <= 2000 and str(item["content"]).strip()
        for item in data
    )


# --- G11 / D4 / N6: ドキュメント・CI 契約 -----------------------------------


def test_g11_d4_n6_docs_and_ci_parity() -> None:
    ci_text = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "scripts/scan_secrets.py" in ci_text

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "--queue-dir" in readme
    assert "outbox/" in readme and "metrics/" in readme
    assert "DNS リバインディング" in readme
    assert "http_proxy" in readme and "https_proxy" in readme
    assert "qa weekly" in readme
    assert "http://example.com.aa/abc/def" in readme
    assert "utf-8-sig" in readme and "strict=True" in readme

    agents = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "examples/real/{queue,discord,x}/" in agents
