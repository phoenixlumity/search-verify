#!/usr/bin/env python3
"""Deterministic verification helpers for search-verify:
1. Tiered quote matching (exact vs NFKC/whitespace-normalized) with context-window budget.
2. Structured arithmetic consistency checks (sum_check, ratio_check) without dynamic eval.
3. Assertable regression test runner (--run-cases).
"""

from __future__ import annotations

import argparse
import html
import json
import math
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any


def normalize_text(text: str) -> str:
    """Apply NFKC normalization, HTML entity decoding, and whitespace collapsing.

    Intentionally does NOT rewrite distinct math or unit notations (e.g. MiB vs MB).
    """
    unescaped = html.unescape(text)
    nfkc = unicodedata.normalize("NFKC", unescaped)
    return re.sub(r"\s+", " ", nfkc).strip()


def verify_quote(
    source_text: str,
    claim: str,
    title: str = "",
    window: int = 3,
    preview_limit: int = 15,
) -> dict[str, Any]:
    """Check whether `claim` appears in `source_text` at exact or normalized level."""
    lines = source_text.splitlines()

    # 1. Exact substring match (per-line or full-text)
    if claim and claim in source_text:
        hit_idx = next((i for i, ln in enumerate(lines) if claim in ln), None)
        if hit_idx is not None:
            start = max(0, hit_idx - window)
            end = min(len(lines), hit_idx + window + 1)
            excerpt = lines[start:end]
            hit_line = hit_idx + 1
        else:
            excerpt = [claim]
            hit_line = None
        return {
            "match_level": "exact",
            "title": title,
            "hit_line": hit_line,
            "matched_raw_excerpt": excerpt,
            "note": "Exact substring matched; confirm semantic support in context.",
        }

    # 2. Normalized match (NFKC + whitespace collapse + HTML entity decode)
    norm_claim = normalize_text(claim)
    if norm_claim:
        for i, ln in enumerate(lines):
            if norm_claim in normalize_text(ln):
                start = max(0, i - window)
                end = min(len(lines), i + window + 1)
                return {
                    "match_level": "normalized",
                    "title": title,
                    "hit_line": i + 1,
                    "matched_raw_excerpt": lines[start:end],
                    "note": "Normalized match (NFKC/whitespace); inspect raw excerpt to verify notation.",
                }
        if norm_claim in normalize_text(source_text):
            return {
                "match_level": "normalized",
                "title": title,
                "hit_line": None,
                "matched_raw_excerpt": lines[:preview_limit],
                "note": "Normalized match across line boundaries; inspect preview lines.",
            }

    # 3. No match: return bounded identity preview only
    return {
        "match_level": "none",
        "title": title,
        "hit_line": None,
        "matched_raw_excerpt": [],
        "preview_lines": lines[:preview_limit],
        "note": "Claim not found in source text; verify page identity via title and preview_lines.",
    }


def cross_check_sources(
    source_a_text: str,
    source_b_text: str,
    claim: str,
    title_a: str = "Source A",
    title_b: str = "Source B",
    window: int = 3,
) -> dict[str, Any]:
    """Verify whether `claim` is corroborated across two independent source texts."""
    res_a = verify_quote(source_a_text, claim, title=title_a, window=window)
    res_b = verify_quote(source_b_text, claim, title=title_b, window=window)
    hit_a = res_a["match_level"] != "none"
    hit_b = res_b["match_level"] != "none"

    if hit_a and hit_b:
        cross_status = "both_matched"
    elif hit_a or hit_b:
        cross_status = "single_matched"
    else:
        cross_status = "none_matched"

    return {
        "cross_status": cross_status,
        "claim": claim,
        "source_a": res_a,
        "source_b": res_b,
        "note": "Confirm domain/institutional independence and semantic alignment before finalizing.",
    }


def check_math(spec: dict[str, Any]) -> dict[str, Any]:
    """Run deterministic arithmetic consistency checks on structured JSON inputs."""
    check_type = spec.get("type")

    if check_type == "sum_check":
        parts = spec.get("parts")
        total = spec.get("total")
        if not isinstance(parts, list) or not isinstance(total, (int, float)):
            return {"status": "error", "reason": "sum_check requires list 'parts' and numeric 'total'"}
        computed_sum = sum(parts)
        diff = total - computed_sum
        expected_missing = spec.get("expected_missing")
        if expected_missing is not None:
            consistent = math.isclose(diff, expected_missing, rel_tol=1e-9, abs_tol=1e-9)
        else:
            consistent = math.isclose(diff, 0, rel_tol=1e-9, abs_tol=1e-9)
        return {
            "type": "sum_check",
            "consistent": consistent,
            "computed_sum": computed_sum,
            "total": total,
            "difference": diff,
            "expected_missing": expected_missing,
        }

    if check_type == "ratio_check":
        mode = spec.get("mode", "share")
        claimed_ratio = spec.get("claimed_ratio")
        is_percent = bool(spec.get("is_percent", False))
        if not isinstance(claimed_ratio, (int, float)):
            return {"status": "error", "reason": "ratio_check requires numeric 'claimed_ratio'"}

        if mode == "share":
            num = spec.get("numerator")
            den = spec.get("denominator")
            if not (isinstance(num, (int, float)) and isinstance(den, (int, float))):
                return {"status": "error", "reason": "share mode requires numeric 'numerator' and 'denominator'"}
            if den == 0:
                return {"type": "ratio_check", "mode": mode, "consistent": False, "reason": "zero_denominator"}
            computed = num / den
        elif mode == "growth":
            prev = spec.get("previous")
            curr = spec.get("current")
            if not (isinstance(prev, (int, float)) and isinstance(curr, (int, float))):
                return {"status": "error", "reason": "growth mode requires numeric 'previous' and 'current'"}
            if prev == 0:
                return {"type": "ratio_check", "mode": mode, "consistent": False, "reason": "zero_baseline"}
            computed = (curr - prev) / prev
        else:
            return {"status": "error", "reason": f"unsupported ratio_check mode: {mode}"}

        computed_scaled = computed * 100.0 if is_percent else computed
        default_tol = 0.05 if is_percent else 1e-3
        abs_tol = float(spec.get("abs_tol", default_tol))
        consistent = math.isclose(computed_scaled, claimed_ratio, rel_tol=1e-4, abs_tol=abs_tol)
        return {
            "type": "ratio_check",
            "mode": mode,
            "consistent": consistent,
            "computed_value": round(computed_scaled, 6),
            "claimed_ratio": claimed_ratio,
            "is_percent": is_percent,
            "reason": None if consistent else f"computed {computed_scaled:.4f} differs from claimed {claimed_ratio}",
        }

    return {"status": "error", "reason": f"unsupported math check type: {check_type}"}


def cross_check(spec: dict[str, Any]) -> dict[str, Any]:
    """Cross-check two source texts against a claim OR verify upstream independence and value consistency."""
    if "source_a_text" in spec and "source_b_text" in spec:
        claim = str(spec.get("claim", ""))
        res_a = verify_quote(str(spec["source_a_text"]), claim, title=str(spec.get("title_a", "")))
        res_b = verify_quote(str(spec["source_b_text"]), claim, title=str(spec.get("title_b", "")))
        hit_a = res_a["match_level"] != "none"
        hit_b = res_b["match_level"] != "none"
        if hit_a and hit_b:
            cross_status = "both_matched"
            verdict = "已核实（交叉确认）"
        elif hit_a or hit_b:
            cross_status = "single_matched"
            verdict = "已核实（单源）"
        else:
            cross_status = "none_matched"
            verdict = "无法核实"
        return {
            "type": "cross_check",
            "mode": "text_pair",
            "cross_status": cross_status,
            "verdict": verdict,
            "match_a": res_a["match_level"],
            "match_b": res_b["match_level"],
        }

    sources = spec.get("sources")
    if not isinstance(sources, list) or len(sources) < 2:
        return {"status": "error", "reason": "cross_check requires a 'sources' list with at least 2 entries"}

    domains = {str(s.get("domain", "")).strip().lower() for s in sources if s.get("domain")}
    upstreams = [str(s.get("upstream_origin", "")).strip().lower() for s in sources if s.get("upstream_origin")]
    distinct_upstreams = sorted(set(upstreams))

    echo_chamber = False
    if len(upstreams) >= 2 and len(distinct_upstreams) < 2:
        echo_chamber = True
    elif domains and len(domains) < 2:
        echo_chamber = True

    if echo_chamber:
        return {
            "type": "cross_check",
            "independent": False,
            "echo_chamber": True,
            "conflict": False,
            "verdict": "无效交叉（同源回声）",
            "distinct_upstreams": distinct_upstreams,
            "distinct_domains": sorted(domains),
            "reason": "Sources share the same upstream_origin or domain; not an independent cross-check.",
        }

    tol = float(spec.get("value_tol", 1e-3))
    numeric_vals = [float(s["value"]) for s in sources if isinstance(s.get("value"), (int, float))]
    conflict = False
    reason = None

    if len(numeric_vals) >= 2:
        base = numeric_vals[0]
        if any(not math.isclose(v, base, rel_tol=1e-4, abs_tol=tol) for v in numeric_vals[1:]):
            conflict = True
            reason = f"Numeric values diverge across independent sources: {numeric_vals}"
    else:
        norm_claims = {normalize_text(str(s.get("claim", ""))) for s in sources if s.get("claim")}
        if len(norm_claims) >= 2:
            conflict = True
            reason = "Normalized claims diverge across independent sources; inspect contexts."

    verdict = "有冲突" if conflict else "已核实（交叉确认）"
    return {
        "type": "cross_check",
        "independent": True,
        "echo_chamber": False,
        "conflict": conflict,
        "verdict": verdict,
        "distinct_upstreams": distinct_upstreams,
        "distinct_domains": sorted(domains),
        "reason": reason,
    }


def run_regression_cases(cases_path: Path) -> tuple[bool, list[dict[str, Any]]]:
    """Execute assertable regression cases and return (all_passed, results)."""
    payload = json.loads(cases_path.read_text(encoding="utf-8"))
    cases = payload.get("cases", [])
    results: list[dict[str, Any]] = []
    all_passed = True

    for case in cases:
        cid = case["id"]
        kind = case["kind"]
        passed = False
        detail: dict[str, Any] = {}

        if kind == "quote":
            res = verify_quote(
                source_text=case["source_text"],
                claim=case["claim"],
                title=case.get("title", ""),
            )
            passed = res["match_level"] == case["expected_match"]
            detail = {
                "expected_match": case["expected_match"],
                "actual_match": res["match_level"],
                "expected_verdict": case.get("expected_verdict"),
                "expected_failure_point": case.get("expected_failure_point"),
            }
        elif kind == "math-check":
            res = check_math(case["math_spec"])
            passed = res.get("consistent") == case["expected_consistent"]
            detail = {
                "expected_consistent": case["expected_consistent"],
                "actual_consistent": res.get("consistent"),
                "expected_verdict": case.get("expected_verdict"),
                "expected_failure_point": case.get("expected_failure_point"),
                "output": res,
            }
        elif kind == "cross-check":
            if "expected_cross_status" in case:
                res = cross_check({
                    "source_a_text": case["source_a_text"],
                    "source_b_text": case["source_b_text"],
                    "claim": case["claim"],
                    "title_a": case.get("title_a", ""),
                    "title_b": case.get("title_b", ""),
                })
                passed = res.get("cross_status") == case["expected_cross_status"]
                detail = {
                    "expected_cross_status": case["expected_cross_status"],
                    "actual_cross_status": res.get("cross_status"),
                    "expected_verdict": case.get("expected_verdict"),
                    "actual_verdict": res.get("verdict"),
                    "output": res,
                }
            else:
                res = cross_check(case["cross_spec"])
                passed = (
                    res.get("independent") == case["expected_independent"]
                    and res.get("conflict") == case["expected_conflict"]
                )
                detail = {
                    "expected_independent": case["expected_independent"],
                    "actual_independent": res.get("independent"),
                    "expected_conflict": case["expected_conflict"],
                    "actual_conflict": res.get("conflict"),
                    "expected_verdict": case.get("expected_verdict"),
                    "actual_verdict": res.get("verdict"),
                    "output": res,
                }
        elif kind == "cross-check":
            res = cross_check_sources(
                source_a_text=case["source_a_text"],
                source_b_text=case["source_b_text"],
                claim=case["claim"],
                title_a=case.get("title_a", "Source A"),
                title_b=case.get("title_b", "Source B"),
            )
            passed = res["cross_status"] == case["expected_cross_status"]
            detail = {
                "expected_cross_status": case["expected_cross_status"],
                "actual_cross_status": res["cross_status"],
                "expected_verdict": case.get("expected_verdict"),
                "expected_failure_point": case.get("expected_failure_point"),
            }
        else:
            detail = {"error": f"unknown case kind: {kind}"}

        if not passed:
            all_passed = False
        results.append({"id": cid, "passed": passed, **detail})

    return all_passed, results


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Deterministic verification tools for search-verify.")
    subparsers = parser.add_subparsers(dest="command")

    q_parser = subparsers.add_parser("quote", help="Verify exact or normalized quote in text")
    q_parser.add_argument("--source-file", help="Path to extracted plain text file")
    q_parser.add_argument("--source-text", help="Inline source text")
    q_parser.add_argument("--claim", required=True, help="Target claim or quote string")
    q_parser.add_argument("--title", default="", help="Optional page title for identity display")
    q_parser.add_argument("--window", type=int, default=3, help="Context lines around hit")

    m_parser = subparsers.add_parser("math-check", help="Run structured arithmetic consistency check")
    m_parser.add_argument("--input-json", help="Inline JSON string")
    m_parser.add_argument("--json-file", help="Path to JSON file")

    c_parser = subparsers.add_parser("cross-check", help="Cross-verify across two source texts or multi-source metadata JSON")
    c_parser.add_argument("--input-json", help="Inline JSON string for multi-source independence/conflict check")
    c_parser.add_argument("--json-file", help="Path to JSON file for multi-source check")
    c_parser.add_argument("--source-a", help="Path to first extracted plain text file")
    c_parser.add_argument("--source-b", help="Path to second independent plain text file")
    c_parser.add_argument("--claim", help="Target claim or quote string (with --source-a/--source-b)")
    c_parser.add_argument("--title-a", default="Source A", help="Optional title for Source A")
    c_parser.add_argument("--title-b", default="Source B", help="Optional title for Source B")
    c_parser.add_argument("--window", type=int, default=3, help="Context lines around hit")

    parser.add_argument("--run-cases", help="Path to regression_cases.json to run assertable tests")

    args = parser.parse_args()

    if args.run_cases:
        ok, results = run_regression_cases(Path(args.run_cases))
        print(json.dumps({"all_passed": ok, "total": len(results), "results": results}, ensure_ascii=False, indent=2))
        return 0 if ok else 1

    if args.command == "quote":
        if args.source_file:
            src = Path(args.source_file).read_text(encoding="utf-8")
        elif args.source_text is not None:
            src = args.source_text
        else:
            print(json.dumps({"error": "provide --source-file or --source-text"}), file=sys.stderr)
            return 2
        res = verify_quote(src, args.claim, title=args.title, window=args.window)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "math-check":
        if args.json_file:
            spec = json.loads(Path(args.json_file).read_text(encoding="utf-8"))
        elif args.input_json:
            spec = json.loads(args.input_json)
        else:
            print(json.dumps({"error": "provide --input-json or --json-file"}), file=sys.stderr)
            return 2
        res = check_math(spec)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("status") != "error" else 2

    if args.command == "cross-check":
        if args.json_file or args.input_json:
            spec = json.loads(Path(args.json_file).read_text(encoding="utf-8")) if args.json_file else json.loads(args.input_json)
            res = cross_check(spec)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("status") != "error" else 2
        if args.source_a and args.source_b and args.claim:
            src_a = Path(args.source_a).read_text(encoding="utf-8")
            src_b = Path(args.source_b).read_text(encoding="utf-8")
            res = cross_check_sources(src_a, src_b, args.claim, title_a=args.title_a, title_b=args.title_b, window=args.window)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        print(json.dumps({"error": "provide --input-json/--json-file OR --source-a, --source-b, and --claim"}), file=sys.stderr)
        return 2

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
