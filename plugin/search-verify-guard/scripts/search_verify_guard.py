#!/usr/bin/env python3
"""
Antigravity Global Search-Verify Guard Hook (Tier A: Mandatory Tagging & Quality Gate)

Enforces automatic search-verify activation and output quality whenever web search
is invoked, regardless of whether the user explicitly requested verification:
  1. PostToolUse (search_web / run_command / file writes):
     Tracks whether web search was called in the current turn, whether
     fetch_and_extract.py / verify_evidence.py was executed, and which
     markdown/text files were written after search.
  2. PreInvocation:
     Resets per-turn state at invocationNum == 0. Immediately after any
     search_web call, injects a crisp, example-backed systemMessage locking
     the exact [P*A] + plain-language tiering + objective anchor format.
  3. Stop:
     When the model tries to finish a turn that called search_web
     (terminationReason == "NO_TOOL_CALL" and continuationActive == False),
     inspects the latest model response (and post-search written files) for:
       a) [P1-P3·A1-A4] evidence tags,
       b) at least one http(s):// source URL,
       c) absence of banned empty praise ("具高学术认可度", "官方权威", etc.),
       d) absence of internal workflow chatter on evidence-tag lines ("后续L1", "L1事实卡", etc.).
     If any check fails, returns {"decision": "continue"} once to force compliance.
"""

from __future__ import annotations

import json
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
URL_PATTERN = re.compile(r"https?://[^\s\)\]>\"']+", re.I)
EXEMPT_PHRASE_PATTERN = re.compile(
    r"(本次检索结果未采用|未采用本次检索|检索结果未采用|检索未发现有效|search results not used)",
    re.I,
)
BANNED_PRAISE_PATTERN = re.compile(
    r"(具高学术认可度|极高学术认可度|高度学术认可度|权威发布机构|官方权威来源|顶级权威)",
)
PROCESS_BLOAT_PATTERN = re.compile(
    r"(?:后续\s*L1|L1\s*事实卡|后续将以|将交叉核对|后续核对)",
    re.I,
)

REMINDER_MESSAGE = (
    "[search-verify-guard 自动触发] 本轮已调用联网检索（search_web），摘要仅属 P3 线索。\n"
    "请严格按以下格式逐条输出（核心依据须先用 fetch_and_extract.py 抓一手页核验）：\n"
    "- 格式：`[P×A 核验状态]` + 一句外行能懂的梯队/效力定位 + `（机构/分区/顶会等级/文号 + 必要权衡，约25–45字）` + 落地页 URL\n"
    "- 正例：`[P3·A1 仅摘要] 《自然》旗下 AI 顶刊 Nature Machine Intelligence（SCIE 一区，同行评审；官网反爬拦截仅核对摘要）`\n"
    "- 正例：`[P1·A2 已核实] 康奈尔大学运营的全球主流预印本库 arXiv 原文（平台正规可溯源，但未经同行评审）`\n"
    "- 正例：`[P1·A1 已核实] IETF 批准的现行 HTTP 协议国际标准（STD 97 / RFC 9110）`\n"
    "- 禁止：只写期刊/机构名不写梯队、使用“具高学术认可度/官方权威”等空词、或把“后续L1事实卡/将如何处理”的流程流水账塞进地位说明；未知地位标 `[地位未核实]`；未采用检索结果须明确写“本次检索结果未采用”。"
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
        file_size = target_path.stat().st_size
        read_size = min(file_size, 512 * 1024)
        with target_path.open("rb") as f:
            if file_size > read_size:
                f.seek(file_size - read_size)
                raw = f.read().decode("utf-8", errors="replace")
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


def validate_output_quality(combined_text: str) -> list[str]:
    """Return list of quality violation reasons; empty list means compliant."""
    if EXEMPT_PHRASE_PATTERN.search(combined_text):
        return []

    violations: list[str] = []
    if not EVIDENCE_TAG_PATTERN.search(combined_text):
        violations.append("缺少 `[P1-P3·A1-A4]` 双维度证据标签")

    if not URL_PATTERN.search(combined_text):
        violations.append("缺少实际核验过的 `http(s)://` 落地页 URL")

    praise_match = BANNED_PRAISE_PATTERN.search(combined_text)
    if praise_match:
        violations.append(f"包含空洞形容词禁词“{praise_match.group(0)}”，必须替换为客观梯队/效力定位与机构依据")

    for line in combined_text.splitlines():
        if EVIDENCE_TAG_PATTERN.search(line) and PROCESS_BLOAT_PATTERN.search(line):
            violations.append("来源地位说明中混入了内部流程流水账（如“后续L1/L1事实卡/将交叉核对”），请删除过程废话并仅保留客观地位与权衡")
            break

    return violations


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

    if continuation_active or termination_reason != "NO_TOOL_CALL":
        save_state(state_path, reset_turn_state(conv_id))
        return {}

    transcript_path = str(payload.get("transcriptPath") or "")
    model_text = read_latest_turn_model_text(transcript_path)
    files_text = read_written_files_text(state.get("written_files") or [])
    combined_text = f"{model_text}\n{files_text}"

    violations = validate_output_quality(combined_text)
    if not violations:
        save_state(state_path, reset_turn_state(conv_id))
        return {}

    issues_str = "；".join(violations)
    return {
        "decision": "continue",
        "reason": (
            f"[search-verify-guard 门禁拦截] 本轮已调用 search_web，但输出存在以下规范违规：{issues_str}。\n"
            "请立即按以下格式修正后重新输出："
            "`[P×A 核验状态] 外行能懂的梯队/效力定位（机构/分区/等级/文号 + 必要权衡，约25–45字）` + 出处 + 核验 URL；"
            "若检索结果未采用，请明确写“本次检索结果未采用”。"
        ),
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
        print("{}")


if __name__ == "__main__":
    main()
