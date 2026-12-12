#!/usr/bin/env python3
"""Fetch a primary web page, follow redirects, and extract clean text with audit metadata."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
from html.parser import HTMLParser
import json
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


SEARCH_ENGINE_HOSTS = (
    "www.google.com",
    "google.com",
    "www.bing.com",
    "bing.com",
    "www.baidu.com",
    "baidu.com",
    "duckduckgo.com",
)

BLOCK_MARKERS = (
    "verify you are human",
    "captcha",
    "hcaptcha",
    "recaptcha",
    "turnstile",
    "access denied",
    "please log in",
    "sign in to continue",
    "请先登录",
    "人机验证",
    "访问受限",
)


class _TextExtractor(HTMLParser):
    """Minimal HTML-to-text extractor skipping script, style, and noscript blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self._chunks: list[str] = []
        self._block_tags = {
            "p", "div", "br", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"
        }

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript", "svg"}:
            self._skip_depth += 1
        elif t == "title":
            self._in_title = True
        elif t in self._block_tags and self._skip_depth == 0:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript", "svg"} and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title":
            self._in_title = False
        elif t in self._block_tags and self._skip_depth == 0:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_title(self) -> str:
        return re.sub(r"\s+", " ", "".join(self.title_parts)).strip()

    def get_lines(self) -> list[str]:
        raw = "".join(self._chunks)
        lines: list[str] = []
        for line in raw.splitlines():
            cleaned = re.sub(r"[ \t\r\f\v]+", " ", line).strip()
            if cleaned:
                lines.append(cleaned)
        return lines


def _is_search_results_page(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path.lower()
    if host in SEARCH_ENGINE_HOSTS and (path in {"/search", "/s", "/"} or parsed.query):
        return True
    return False


def _detect_block_reason(lines: list[str], final_url: str) -> str | None:
    if _is_search_results_page(final_url):
        return "landed_on_search_results_page"
    joined = "\n".join(lines)
    if len(joined) < 40:
        return "empty_or_too_short_body"
    lowered = joined.lower()
    for marker in BLOCK_MARKERS:
        if marker in lowered and len(joined) < 1500:
            return f"blocked_or_login_wall:{marker}"
    return None


def _fetch_via_curl(url: str, timeout: int) -> tuple[bytes, int | None, str, str, str | None]:
    """Fallback to Windows curl.exe (uses system SChannel cert store, preserves TLS verification)."""
    sentinel = "__CURL_META__"
    cmd = [
        "curl.exe",
        "-sSL",
        "--max-time",
        str(timeout),
        "-A",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "-w",
        f"\n{sentinel}%{{http_code}}|%{{url_effective}}|%{{content_type}}",
        url,
    ]
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0:
        err_msg = proc.stderr.decode("utf-8", errors="replace").strip()
        return b"", None, url, "", f"curl_error:{proc.returncode}:{err_msg}"
    raw = proc.stdout
    marker = f"\n{sentinel}".encode("utf-8")
    idx = raw.rfind(marker)
    if idx == -1:
        return raw, None, url, "", None
    body = raw[:idx]
    meta_str = raw[idx + len(marker):].decode("utf-8", errors="replace").strip()
    parts = meta_str.split("|", 2)
    status = int(parts[0]) if parts[0].isdigit() else None
    final_url = parts[1] if len(parts) > 1 and parts[1] else url
    ctype = parts[2] if len(parts) > 2 else ""
    if status is not None and status >= 400:
        return b"", status, final_url, ctype, f"http_error:{status}"
    return body, status, final_url, ctype, None


def fetch_url(url: str, timeout: int = 15) -> tuple[dict[str, Any], str]:
    """Fetch URL, follow redirects, and return (metadata_dict, extracted_text)."""
    fetched_at = dt.datetime.now(dt.timezone.utc).isoformat()
    meta: dict[str, Any] = {
        "initial_url": url,
        "final_url": url,
        "http_status": None,
        "content_type": None,
        "fetched_at": fetched_at,
        "content_sha256": None,
        "title": "",
        "text_length": 0,
        "preview_lines": [],
        "status": "error",
        "error_reason": None,
    }

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            meta["http_status"] = getattr(resp, "status", resp.getcode())
            meta["final_url"] = resp.geturl()
            content_type = resp.headers.get("Content-Type", "")
            meta["content_type"] = content_type
            raw_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        meta["http_status"] = exc.code
        meta["final_url"] = exc.geturl() or url
        meta["error_reason"] = f"http_error:{exc.code}"
        return meta, ""
    except Exception as exc:
        err_str = str(exc)
        if "CERTIFICATE_VERIFY_FAILED" in err_str and shutil.which("curl.exe"):
            raw_bytes, curl_status, curl_final_url, curl_ctype, curl_err = _fetch_via_curl(url, timeout)
            if curl_err:
                meta["error_reason"] = curl_err
                return meta, ""
            meta["http_status"] = curl_status
            meta["final_url"] = curl_final_url or url
            meta["content_type"] = curl_ctype
        else:
            meta["error_reason"] = f"network_error:{type(exc).__name__}:{exc}"
            return meta, ""

    meta["content_sha256"] = hashlib.sha256(raw_bytes).hexdigest()

    ctype_lower = (meta["content_type"] or "").lower()
    if ctype_lower.startswith("image/") or "application/pdf" in ctype_lower:
        meta["error_reason"] = f"non_html_primary_source:{ctype_lower.split(';')[0]}"
        return meta, ""

    charset_match = re.search(r"charset=([\w-]+)", ctype_lower)
    encoding = charset_match.group(1) if charset_match else "utf-8"
    try:
        decoded = raw_bytes.decode(encoding, errors="replace")
    except LookupError:
        decoded = raw_bytes.decode("utf-8", errors="replace")

    if "html" in ctype_lower or "<html" in decoded[:500].lower():
        parser = _TextExtractor()
        parser.feed(decoded)
        parser.close()
        title = html.unescape(parser.get_title())
        lines = parser.get_lines()
    else:
        title = ""
        lines = [line.strip() for line in decoded.splitlines() if line.strip()]

    text = "\n".join(lines)
    meta["title"] = title
    meta["text_length"] = len(text)
    meta["preview_lines"] = lines[:15]

    block_reason = _detect_block_reason(lines, meta["final_url"])
    if block_reason:
        meta["error_reason"] = block_reason
        return meta, text

    meta["status"] = "ok"
    return meta, text


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Fetch a primary URL and extract clean text + metadata.")
    parser.add_argument("--url", required=True, help="Target URL to fetch")
    parser.add_argument("--timeout", type=int, default=15, help="Request timeout in seconds")
    parser.add_argument("--out-text", help="Optional path to write extracted clean text")
    args = parser.parse_args()

    meta, text = fetch_url(args.url, timeout=args.timeout)
    if args.out_text and text:
        out_path = Path(args.out_text)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
        meta["out_text"] = str(out_path)

    print(json.dumps(meta, ensure_ascii=False, indent=2))
    return 0 if meta["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
