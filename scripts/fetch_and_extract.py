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
import xml.etree.ElementTree as ET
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
    "cookies must be enabled",
    "enable cookies",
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


def _fetch_via_curl(url: str, timeout: int, curl_bin: str = "curl") -> tuple[bytes, int | None, str, str, str | None]:
    """Fallback to system curl (uses OS TLS cert store, preserves TLS verification)."""
    sentinel = "__CURL_META__"
    cmd = [
        curl_bin,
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


def _fetch_raw(url: str, timeout: int) -> tuple[bytes, int | None, str, str, str | None]:
    """Fetch raw bytes via urllib with system curl fallback."""
    body, status, final_url, ctype, err = _fetch_via_urllib(url, timeout)
    curl_bin = shutil.which("curl.exe") or shutil.which("curl")
    if err and err.startswith("urllib_error:") and curl_bin:
        body, status, final_url, ctype, err = _fetch_via_curl(url, timeout, curl_bin)
    return body, status, final_url, ctype, err


def _extract_xml_text(elem: ET.Element | None) -> str:
    if elem is None:
        return ""
    return re.sub(r"\s+", " ", "".join(elem.itertext())).strip()


def _try_ncbi_official_api(url: str, timeout: int) -> tuple[str, list[str], str, int | None, str] | None:
    """Use official free NCBI E-utilities / Europe PMC APIs when PubMed/PMC web pages hit cookie/CAPTCHA gates."""
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path.strip("/")

    pmid_match = re.search(r"(?:^|/)(\d{5,10})(?:/|$)", path) if "pubmed.ncbi.nlm.nih.gov" in host else None
    pmc_match = re.search(r"(?:^|/)(PMC\d{4,10})(?:/|$)", path, re.IGNORECASE) if "pmc.ncbi.nlm.nih.gov" in host else None

    if pmid_match:
        pmid = pmid_match.group(1)
        api_url = f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pubmed&id={pmid}&retmode=xml"
        body, status, eff_url, ctype, err = _fetch_raw(api_url, timeout)
        if err or not body:
            return None
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            return None
        title = _extract_xml_text(root.find(".//ArticleTitle"))
        journal = _extract_xml_text(root.find(".//Journal/Title"))
        year = _extract_xml_text(root.find(".//JournalIssue/PubDate/Year")) or _extract_xml_text(root.find(".//JournalIssue/PubDate/MedlineDate"))
        doi_el = root.find(".//ArticleId[@IdType='doi']")
        doi = _extract_xml_text(doi_el)
        lines: list[str] = []
        if title:
            lines.append(title)
        meta = " | ".join(x for x in [journal, year, f"PMID: {pmid}", f"doi: {doi}" if doi else ""] if x)
        if meta:
            lines.append(meta)
        abs_parts = [_extract_xml_text(el) for el in root.findall(".//Abstract/AbstractText")]
        lines.extend(p for p in abs_parts if p)
        if lines:
            return title, lines, eff_url, status, ctype or "application/xml"
        return None

    if pmc_match:
        pmcid = pmc_match.group(1).upper()
        for api_url in (
            f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pmc&id={pmcid}&retmode=xml",
            f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML",
        ):
            body, status, eff_url, ctype, err = _fetch_raw(api_url, timeout)
            if err or not body:
                continue
            try:
                root = ET.fromstring(body)
            except ET.ParseError:
                continue
            title = _extract_xml_text(root.find(".//article-meta//article-title"))
            journal = _extract_xml_text(root.find(".//journal-meta//journal-title"))
            doi_el = root.find(".//article-meta/article-id[@pub-id-type='doi']")
            doi = _extract_xml_text(doi_el)
            lines = []
            if title:
                lines.append(title)
            meta = " | ".join(x for x in [journal, pmcid, f"doi: {doi}" if doi else ""] if x)
            if meta:
                lines.append(meta)
            for el in root.findall(".//abstract//p") + root.findall(".//body//p"):
                txt = _extract_xml_text(el)
                if txt:
                    lines.append(txt)
            if len("\n".join(lines)) >= 80:
                return title, lines, eff_url, status, ctype or "application/xml"
        return None

    return None


def fetch_page(url: str, timeout: int = 15, out_file: Path | None = None) -> dict[str, Any]:
    """Fetch a web page, extract text, and return structured audit metadata."""
    body, status, final_url, ctype, err = _fetch_raw(url, timeout)

    fetched_at = dt.datetime.now(dt.timezone.utc).isoformat()
    if err:
        api_res = _try_ncbi_official_api(final_url, timeout) or _try_ncbi_official_api(url, timeout)
        if api_res:
            title, lines, final_url, status, ctype = api_res
            text = "\n".join(lines)
            sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if out_file:
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_text(text, encoding="utf-8")
            return {
                "ok": True,
                "reachability": "ok",
                "resolved_via": "official_ncbi_api",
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
        api_res = _try_ncbi_official_api(final_url, timeout) or _try_ncbi_official_api(url, timeout)
        if api_res:
            title, lines, final_url, status, ctype = api_res
            text = "\n".join(lines)
            sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if out_file:
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_text(text, encoding="utf-8")
            return {
                "ok": True,
                "reachability": "ok",
                "resolved_via": "official_ncbi_api",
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
