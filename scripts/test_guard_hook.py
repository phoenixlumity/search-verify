#!/usr/bin/env python3
"""Regression tests for plugin/search-verify-guard/scripts/search_verify_guard.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    plugin_dir = repo_root / "plugin" / "search-verify-guard"
    script = plugin_dir / "scripts" / "search_verify_guard.py"

    for manifest in ("plugin.json", "hooks.json"):
        data = json.loads((plugin_dir / manifest).read_text(encoding="utf-8"))
        assert isinstance(data, dict), f"Invalid JSON manifest: {manifest}"

    def run_hook(payload: dict) -> dict:
        proc = subprocess.run(
            [sys.executable, str(script)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            cwd=str(plugin_dir),
            check=True,
        )
        return json.loads(proc.stdout.strip())

    with tempfile.TemporaryDirectory() as tmp:
        tmp_p = Path(tmp)
        conv_id = "ci-test-conv"
        transcript = tmp_p / "transcript.jsonl"
        base = {
            "conversationId": conv_id,
            "artifactDirectoryPath": str(tmp_p),
            "transcriptPath": str(transcript),
        }

        def trigger_search(step: int) -> None:
            assert (
                run_hook(
                    {
                        **base,
                        "hookEventName": "PostToolUse",
                        "stepIdx": step,
                        "toolCall": {"name": "search_web", "args": {"query": f"q{step}"}},
                    }
                )
                == {}
            )

        def write_turn(user_msg: str, model_msg: str) -> None:
            transcript.write_text(
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": user_msg})
                + "\n"
                + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": model_msg})
                + "\n",
                encoding="utf-8",
            )

        # 1. PreInvocation(0) resets state
        assert run_hook({**base, "hookEventName": "PreInvocation", "invocationNum": 0}) == {}

        # 2. PostToolUse(search_web) records search
        trigger_search(5)

        # 3. PreInvocation(1) injects systemMessage; PreInvocation(2) debounces
        r3 = run_hook({**base, "hookEventName": "PreInvocation", "invocationNum": 1})
        assert "injectSteps" in r3 and "systemMessage" in r3["injectSteps"][0]
        assert run_hook({**base, "hookEventName": "PreInvocation", "invocationNum": 2}) == {}

        # 4. Stop blocks untagged response after search
        write_turn("q", "Untagged answer.")
        r4 = run_hook({**base, "hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "continuationActive": False})
        assert r4.get("decision") == "continue"

        # 5. Stop allows when continuationActive=True (prevents infinite loop)
        assert run_hook({**base, "hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "continuationActive": True}) == {}

        # 6. Stop blocks when [P1·A1] tag is present WITHOUT a URL
        trigger_search(8)
        write_turn("q2", "[P1·A1 已核实] IETF 批准的现行 HTTP 协议国际标准（STD 97 / RFC 9110）")
        r6 = run_hook({**base, "hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "continuationActive": False})
        assert r6.get("decision") == "continue" and "URL" in r6.get("reason", "")

        # 7. Stop blocks banned empty praise ("具高学术认可度")
        trigger_search(9)
        write_turn("q3", "[P3·A1 仅摘要] 具高学术认可度期刊 https://example.com/paper")
        r7 = run_hook({**base, "hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "continuationActive": False})
        assert r7.get("decision") == "continue" and "具高学术认可度" in r7.get("reason", "")

        # 8. Stop blocks internal workflow chatter on evidence-tag line ("后续L1事实卡")
        trigger_search(10)
        write_turn("q4", "[P3·A1 仅摘要] Nature 旗下期刊（后续 L1 事实卡将交叉核对） https://example.com/nmi")
        r8 = run_hook({**base, "hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "continuationActive": False})
        assert r8.get("decision") == "continue" and "流水账" in r8.get("reason", "")

        # 9. Stop allows compliant output with tag + concise tiering + URL
        trigger_search(11)
        write_turn("q5", "[P1·A1 已核实] IETF 批准的现行 HTTP 协议国际标准（STD 97 / RFC 9110） https://www.rfc-editor.org/rfc/rfc9110.html")
        assert run_hook({**base, "hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "continuationActive": False}) == {}

        # 10. Stop allows when compliant tag + URL is written to a markdown report file
        trigger_search(12)
        report = tmp_p / "report.md"
        report.write_text("# Report\n[P1·A2 已核实] 康奈尔大学运营的全球主流预印本库 arXiv 原文（平台正规可溯源，但未经同行评审） https://arxiv.org/abs/2103.12593", encoding="utf-8")
        run_hook({**base, "hookEventName": "PostToolUse", "stepIdx": 13, "toolCall": {"name": "write_file", "args": {"Path": str(report)}}})
        write_turn("q6", "已写入报告。")
        assert run_hook({**base, "hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "continuationActive": False}) == {}

    print("search-verify-guard hook tests passed (10/10).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
