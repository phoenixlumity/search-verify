#!/usr/bin/env python3
"""Fetch a primary web page, follow redirects, and extract clean text with audit metadata."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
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


def _fetch_via_urllib(url: str, timeout: int) -> tuple[bytes, int | None, str, str, str | None]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            status = getattr(resp, "status", 200)
            final_url = resp.geturl()
            ctype = resp.headers.get("Content-Type", "")
            return body, status, final_url, ctype, None
    except urllib.error.HTTPError as e:
        return b"", e.code, getattr(e, "url", url), "", f"http_error:{e.code}"
    except Exception as e:
        return b"", None, url, "", f"urllib_error:{e}"


def _decode_bytes(raw: bytes, content_type: str) -> str:
    m = re.search(r"charset=([^\s;]+)", content_type, re.IGNORECASE)
    if m:
        try:
            return raw.decode(m.group(1).strip("\"'"), errors="replace")
        except LookupError:
            pass
    for enc in ("utf-8", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def fetch_page(url: str, timeout: int = 15, out_file: Path | None = None) -> dict[str, Any]:
    """Fetch a web page, extract text, and return structured audit metadata."""
    body, status, final_url, ctype, err = _fetch_via_urllib(url, timeout)
    if err and err.startswith("urllib_error:") and shutil.which("curl.exe"):
        body, status, final_url, ctype, err = _fetch_via_curl(url, timeout)

    fetched_at = dt.datetime.now(dt.timezone.utc).isoformat()
    if err:
        return {
            "ok": False,
            "reachability": "blocked" if "403" in err or "401" in err else "failed",
            "requested_url": url,
            "final_url": final_url,
            "http_status": status,
            "content_type": ctype,
            "fetched_at": fetched_at,
            "error": err,
        }

    lower_ctype = ctype.lower()
    if any(t in lower_ctype for t in ("image/", "application/pdf", "application/octet-stream")):
        return {
            "ok": False,
            "reachability": "non_text_carrier",
            "requested_url": url,
            "final_url": final_url,
            "http_status": status,
            "content_type": ctype,
            "fetched_at": fetched_at,
            "error": f"binary_or_image_carrier:{ctype}",
        }

    decoded = _decode_bytes(body, ctype)
    if "html" in lower_ctype or "<html" in decoded[:500].lower():
        parser = _TextExtractor()
        parser.feed(decoded)
        title = parser.get_title()
        lines = parser.get_lines()
    else:
        title = ""
        lines = [ln.strip() for ln in decoded.splitlines() if ln.strip()]

    block_reason = _detect_block_reason(lines, final_url)
    if block_reason:
        return {
            "ok": False,
            "reachability": "blocked",
            "requested_url": url,
            "final_url": final_url,
            "http_status": status,
            "content_type": ctype,
            "title": title,
            "preview_lines": lines[:15],
            "fetched_at": fetched_at,
            "error": block_reason,
        }

    text = "\n".join(lines)
    sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if out_file:
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(text, encoding="utf-8")

    return {
        "ok": True,
        "reachability": "ok",
        "requested_url": url,
        "final_url": final_url,
        "http_status": status,
        "content_type": ctype,
        "title": title,
        "line_count": len(lines),
        "char_count": len(text),
        "sha256": sha256,
        "preview_lines": lines[:15],
        "out_file": str(out_file) if out_file else None,
        "fetched_at": fetched_at,
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Fetch a web page and extract clean text for search-verify.")
    parser.add_argument("url_pos", nargs="?", help="Target URL to fetch")
    parser.add_argument("--url", dest="url_flag", help="Target URL to fetch")
    parser.add_argument("--timeout", type=int, default=15, help="Request timeout in seconds")
    parser.add_argument("--out-text", "--out-file", dest="out_file", help="Optional path to save extracted plain text")
    args = parser.parse_args()

    target_url = args.url_flag or args.url_pos
    if not target_url:
        parser.error("provide a target URL via --url or positional argument")

    out_path = Path(args.out_file) if args.out_file else None
    result = fetch_page(target_url, timeout=args.timeout, out_file=out_path)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
