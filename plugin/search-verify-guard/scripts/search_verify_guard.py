#!/usr/bin/env python3
"""
Antigravity Global Search-Verify Guard Hook (Tier A: Mandatory Tagging & Guided Verification)

Enforces automatic search-verify activation whenever web search is invoked,
regardless of whether the user explicitly requested verification:
  1. PostToolUse (search_web / run_command / file writes):
     Tracks whether web search was called in the current turn, whether
     fetch_and_extract.py / verify_evidence.py was executed, and which
     markdown/text files were written after search.
  2. PreInvocation:
     Resets per-turn state at invocationNum == 0. Immediately after any
     search_web call, injects a high-priority systemMessage reminding the model
     to verify high-risk claims and attach [P1-P3·A1-A4] tags + authority
     endorsement + URL.
  3. Stop:
     When the model tries to finish a turn that called search_web
     (terminationReason == "NO_TOOL_CALL" and continuationActive == False),
     inspects the latest model response (and post-search written files) for
     [P1-P3·A1-A4] evidence tags. If missing, returns {"decision": "continue"}
     once to force compliance without risking infinite loops.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SEARCH_TOOL_NAMES = {"search_web", "web_search"}
FILE_MUTATING_TOOLS = {
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
}
VERIFY_SCRIPT_PATTERN = re.compile(r"(?:fetch_and_extract|verify_evidence)\.py", re.I)
EVIDENCE_TAG_PATTERN = re.compile(r"\bP[1-3]\s*[·•\-\.\/\|]\s*A[1-4]\b", re.I)
EXEMPT_PHRASE_PATTERN = re.compile(
    r"(本次检索结果未采用|未采用本次检索|检索结果未采用|检索未发现有效|search results not used)",
    re.I,
)

REMINDER_MESSAGE = (
    "[search-verify-guard 自动触发] 本轮已执行联网检索（search_web）。"
    "检索返回的聚合摘要仅属于 P3 线索，严禁直接作为已核实事实输出。\n"
    "请严格按 search-verify 规范执行：\n"
    "1. 分级核验：若涉及论文/标准/法规/核心统计数据/技术参数/直接引语（full 模式），"
    "须调用 search-verify 的 fetch_and_extract.py 抓取一手落地页核验正文，必要时交叉检索；"
    "一般检索信息走 quick 模式。\n"
    "2. 强制逐条标注（档位 A 门禁）：最终输出中，每一条检索得出的信息都必须逐条附带 "
    "`[P1-P3·A1-A4 核验状态]` + 精炼地位说明（约25–45字：外行能懂的梯队/效力定位 + 括号内机构/分区/等级/文号及必要权衡，不堆黑话、不打比方、禁用“具高学术认可度”“官方权威”等空洞形容词；未知标 `[地位未核实]`）+ 落地页 URL"
    "（未抓正文者必须诚实标为 `[P3·A? 仅摘要]`，严禁只有裸标签或只在文末笼统声明）。\n"
    "3. 若本次检索结果最终未采用，请在回复中明确说明“本次检索结果未采用”。"
)

STOP_REJECTION_REASON = (
    "[search-verify-guard 门禁拦截] 检测到本轮调用了 search_web，但回复及本轮写入文档中"
    "均未发现 search-verify 要求的 `[P1-P3·A1-A4]` 双维度证据标签。\n"
    "请立即核验来源并按 search-verify Step 4 规范为每条检索信息补全："
    "1) 核验结论与内容；2) 出处名称；3) `[P×A]` 标签 + 精炼地位说明（梯队/效力定位 + 客观依据与权衡，不打比方、禁用空洞形容词）；4) 核验网址链接。"
    "（如本次检索结果未用于回复，请明确说明“本次检索结果未采用”。）"
)


def get_state_path(payload: dict[str, Any]) -> Path:
    artifact_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    conv_id = str(payload.get("conversationId") or "default").strip()
    safe_conv = re.sub(r"[^a-zA-Z0-9_\-]", "_", conv_id)[:64] or "default"
    if artifact_dir:
        scratch_dir = Path(artifact_dir) / "scratch"
        try:
            scratch_dir.mkdir(parents=True, exist_ok=True)
            return scratch_dir / ".search_verify_state.json"
        except Exception:
            pass
    return Path(tempfile.gettempdir()) / f"agy_search_verify_{safe_conv}.json"


def load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {}
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state["updated_at"] = datetime.now(timezone.utc).isoformat()
        state_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


def reset_turn_state(conv_id: str) -> dict[str, Any]:
    return {
        "conversationId": conv_id,
        "search_called": False,
        "reminded": False,
        "fetched": False,
        "queries": [],
        "written_files": [],
        "last_search_step": None,
    }


def extract_written_path(args: dict[str, Any]) -> str:
    for key in ("Path", "TargetFile", "path", "file_path"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def read_latest_turn_model_text(transcript_path_str: str) -> str:
    if not transcript_path_str:
        return ""
    transcript_path = Path(transcript_path_str)
    # Prefer transcript_full.jsonl if present to avoid truncated_fields missing tags
    full_path = transcript_path.parent / "transcript_full.jsonl"
    target_path = full_path if full_path.exists() else transcript_path
    if not target_path.exists():
        return ""

    try:
        # Read tail efficiently (up to last 512 KB)
        file_size = target_path.stat().st_size
        read_size = min(file_size, 512 * 1024)
        with target_path.open("rb") as f:
            if file_size > read_size:
                f.seek(file_size - read_size)
                raw = f.read().decode("utf-8", errors="replace")
                # Drop partial first line
                first_nl = raw.find("\n")
                if first_nl != -1:
                    raw = raw[first_nl + 1 :]
            else:
                raw = f.read().decode("utf-8", errors="replace")

        entries: list[dict[str, Any]] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except Exception:
                continue

        # Find the last explicit user input index
        last_user_idx = -1
        for idx, entry in enumerate(entries):
            if entry.get("source") == "USER_EXPLICIT" or entry.get("type") == "USER_INPUT":
                last_user_idx = idx

        chunks: list[str] = []
        for entry in entries[last_user_idx + 1 :]:
            if entry.get("source") == "MODEL" and entry.get("type") == "PLANNER_RESPONSE":
                content = entry.get("content")
                if isinstance(content, str) and content.strip():
                    chunks.append(content)
        return "\n".join(chunks)
    except Exception:
        return ""


def read_written_files_text(paths: list[str]) -> str:
    chunks: list[str] = []
    for raw_p in paths[-5:]:
        try:
            p = Path(raw_p)
            if not p.exists() or not p.is_file():
                continue
            if p.suffix.lower() not in {".md", ".txt", ".markdown", ".json"}:
                continue
            if p.stat().st_size > 256 * 1024:
                continue
            chunks.append(p.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
    return "\n".join(chunks)


def handle_post_tool_use(payload: dict[str, Any], state_path: Path) -> dict[str, Any]:
    conv_id = str(payload.get("conversationId") or "")
    state = load_state(state_path)
    if state.get("conversationId") != conv_id:
        state = reset_turn_state(conv_id)

    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "").lower()
    args = tool_call.get("args") or {}

    if tool_name in SEARCH_TOOL_NAMES:
        state["search_called"] = True
        state["reminded"] = False
        state["last_search_step"] = payload.get("stepIdx")
        query = args.get("query") or args.get("Query") or ""
        if isinstance(query, str) and query.strip():
            queries = state.setdefault("queries", [])
            queries.append(query.strip()[:200])
            state["queries"] = queries[-10:]
        save_state(state_path, state)
    elif tool_name == "run_command":
        cmd = str(args.get("CommandLine") or args.get("command") or "")
        if VERIFY_SCRIPT_PATTERN.search(cmd):
            state["fetched"] = True
            save_state(state_path, state)
    elif tool_name in FILE_MUTATING_TOOLS and state.get("search_called"):
        fpath = extract_written_path(args)
        if fpath:
            written = state.setdefault("written_files", [])
            if fpath not in written:
                written.append(fpath)
            state["written_files"] = written[-10:]
            save_state(state_path, state)

    return {}


def handle_pre_invocation(payload: dict[str, Any], state_path: Path) -> dict[str, Any]:
    conv_id = str(payload.get("conversationId") or "")
    inv_num = payload.get("invocationNum")

    if inv_num == 0:
        save_state(state_path, reset_turn_state(conv_id))
        return {}

    state = load_state(state_path)
    if state.get("conversationId") != conv_id:
        return {}

    if state.get("search_called") and not state.get("reminded"):
        state["reminded"] = True
        save_state(state_path, state)
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": REMINDER_MESSAGE,
                    }
                }
            ]
        }

    return {}


def handle_stop(payload: dict[str, Any], state_path: Path) -> dict[str, Any]:
    conv_id = str(payload.get("conversationId") or "")
    termination_reason = str(payload.get("terminationReason") or "")
    continuation_active = bool(payload.get("continuationActive"))

    state = load_state(state_path)
    if state.get("conversationId") != conv_id or not state.get("search_called"):
        return {}

    # Never loop infinitely if already forced to continue once, or if not a normal finish
    if continuation_active or termination_reason != "NO_TOOL_CALL":
        save_state(state_path, reset_turn_state(conv_id))
        return {}

    transcript_path = str(payload.get("transcriptPath") or "")
    model_text = read_latest_turn_model_text(transcript_path)
    files_text = read_written_files_text(state.get("written_files") or [])
    combined_text = f"{model_text}\n{files_text}"

    if EVIDENCE_TAG_PATTERN.search(combined_text) or EXEMPT_PHRASE_PATTERN.search(combined_text):
        save_state(state_path, reset_turn_state(conv_id))
        return {}

    return {
        "decision": "continue",
        "reason": STOP_REJECTION_REASON,
    }


def main() -> None:
    try:
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        raw_input = sys.stdin.read()
        if not raw_input.strip():
            print("{}")
            return

        payload = json.loads(raw_input)
        event = str(payload.get("hookEventName") or "")
        state_path = get_state_path(payload)

        if event == "PostToolUse":
            result = handle_post_tool_use(payload, state_path)
        elif event == "PreInvocation":
            result = handle_pre_invocation(payload, state_path)
        elif event == "Stop":
            result = handle_stop(payload, state_path)
        else:
            result = {}

        # ensure_ascii=True prevents Windows CP936/GBK stdout encoding issues
        print(json.dumps(result, ensure_ascii=True))
    except Exception:
        # Fail open so a hook error never breaks the agent loop
        print("{}")


if __name__ == "__main__":
    main()
