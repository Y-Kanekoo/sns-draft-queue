"""外部 URL の検証と、上限・接続先を制限したフィードの取得。"""

from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import unicodedata
import urllib.request
from http.client import HTTPMessage
from pathlib import Path
from typing import IO
from urllib.parse import urlsplit
from xml.parsers import expat

MAX_FEED_BYTES = 5 * 1024 * 1024
TIMEOUT_SECONDS = 20
HOSTNAME_RE = re.compile(r"[\w-]+(?:\.[\w-]+)*\.?")
NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
IPV6_GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")


def is_http_url(value: str) -> bool:
    # urlsplit は改行やタブを黙って取り除くため、分解する前に調べる。
    if "\\" in value or any(
        char.isspace() or unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in value
    ):
        return False
    if not value.startswith(("http://", "https://")):
        return False
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        _ = parts.port  # 不正なポート番号なら ValueError になる。
        if ":" in host:
            ipaddress.ip_address(host)
        elif not HOSTNAME_RE.fullmatch(host):
            return False
    except ValueError:
        return False
    return parts.username is None and parts.password is None


def check_url(value: object, name: str) -> str:
    """認証情報を含まない HTTP(S) URL だけを通す。値はエラーに含めない。"""
    if not isinstance(value, str) or not is_http_url(value):
        raise ValueError(f"{name} は認証情報を含まない HTTP(S) URL で指定してください")
    return value


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.scope_id is not None:
            return False
        if ip in NAT64_WELL_KNOWN:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif embedded := ip.ipv4_mapped or ip.sixtofour:
            ip = embedded
        elif ip not in IPV6_GLOBAL_UNICAST:
            return False
    return ip.is_global and not ip.is_multicast


def check_remote(url: str) -> None:
    """接続先が公開アドレスだけに解決されることを確かめる。"""
    parts = urlsplit(check_url(url, "フィードの接続先"))
    try:
        resolved = socket.getaddrinfo(parts.hostname, parts.port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as error:
        raise ValueError("フィードのホスト名を解決できません") from error
    if not resolved or not all(_is_public(str(entry[4][0])) for entry in resolved):
        raise ValueError("フィードの接続先に内部ネットワークのアドレスは指定できません")


class GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """転送のたびに、最初の URL と同じ検査を行う。"""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        check_remote(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_limited(stream: IO[bytes]) -> bytes:
    content = stream.read(MAX_FEED_BYTES + 1)
    if len(content) > MAX_FEED_BYTES:
        raise ValueError(f"フィードが上限の {MAX_FEED_BYTES // 1024 // 1024} MiB を超えています")
    return content


def fetch_feed(feed: str) -> bytes:
    scheme = urlsplit(feed).scheme
    if scheme == "":
        with Path(feed).open("rb") as stream:
            return _read_limited(stream)
    if scheme not in {"http", "https"}:
        raise ValueError("フィードは HTTP(S) URL またはローカルファイルを指定してください")
    check_remote(feed)
    opener = urllib.request.build_opener(GuardedRedirectHandler)
    try:
        with opener.open(feed, timeout=TIMEOUT_SECONDS) as response:
            return _read_limited(response)
    except http.client.HTTPException as error:
        raise ValueError("フィードの応答を読み取れません") from error


def reject_dtd(content: bytes) -> None:
    """実体展開の前に DTD を拒否する。

    バイト列の検索では UTF-16 を見逃し、CDATA 内の HTML を誤検出するため、
    パーサーの宣言イベントで判定する。ENTITY 宣言は DOCTYPE の中にしか書けない。
    """

    def reject(*_: object) -> None:
        raise ValueError("DTD（DOCTYPE / ENTITY）を含むフィードは読み取れません")

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = reject
    parser.Parse(content, True)
