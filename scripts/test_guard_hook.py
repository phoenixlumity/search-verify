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

        # 1. PreInvocation(0) resets state
        assert run_hook({**base, "hookEventName": "PreInvocation", "invocationNum": 0}) == {}

        # 2. PostToolUse(search_web) records search
        assert (
            run_hook(
                {
                    **base,
                    "hookEventName": "PostToolUse",
                    "stepIdx": 5,
                    "toolCall": {"name": "search_web", "args": {"query": "test query"}},
                }
            )
            == {}
        )

        # 3. PreInvocation(1) injects systemMessage; PreInvocation(2) debounces
        r3 = run_hook({**base, "hookEventName": "PreInvocation", "invocationNum": 1})
        assert "injectSteps" in r3 and "systemMessage" in r3["injectSteps"][0]
        assert run_hook({**base, "hookEventName": "PreInvocation", "invocationNum": 2}) == {}

        # 4. Stop blocks untagged response after search
        transcript.write_text(
            json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "q"})
            + "\n"
            + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Untagged answer."})
            + "\n",
            encoding="utf-8",
        )
        r4 = run_hook(
            {
                **base,
                "hookEventName": "Stop",
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
            }
        )
        assert r4.get("decision") == "continue" and "reason" in r4

        # 5. Stop allows when continuationActive=True (prevents infinite loop)
        assert (
            run_hook(
                {
                    **base,
                    "hookEventName": "Stop",
                    "terminationReason": "NO_TOOL_CALL",
                    "continuationActive": True,
                }
            )
            == {}
        )

        # 6. Stop allows when [P1·A1] tag is present in response
        run_hook(
            {
                **base,
                "hookEventName": "PostToolUse",
                "stepIdx": 8,
                "toolCall": {"name": "search_web", "args": {"query": "test 2"}},
            }
        )
        transcript.write_text(
            json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "q2"})
            + "\n"
            + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "[P1·A1 已核实] 官方原文"})
            + "\n",
            encoding="utf-8",
        )
        assert (
            run_hook(
                {
                    **base,
                    "hookEventName": "Stop",
                    "terminationReason": "NO_TOOL_CALL",
                    "continuationActive": False,
                }
            )
            == {}
        )

        # 7. Stop allows when tag is written to a markdown report file
        run_hook(
            {
                **base,
                "hookEventName": "PostToolUse",
                "stepIdx": 10,
                "toolCall": {"name": "search_web", "args": {"query": "test 3"}},
            }
        )
        report = tmp_p / "report.md"
        report.write_text("# Report\n[P3·A1 仅摘要] 权威期刊摘要", encoding="utf-8")
        run_hook(
            {
                **base,
                "hookEventName": "PostToolUse",
                "stepIdx": 11,
                "toolCall": {"name": "write_file", "args": {"Path": str(report)}},
            }
        )
        transcript.write_text(
            json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "q3"})
            + "\n"
            + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "已写入报告。"})
            + "\n",
            encoding="utf-8",
        )
        assert (
            run_hook(
                {
                    **base,
                    "hookEventName": "Stop",
                    "terminationReason": "NO_TOOL_CALL",
                    "continuationActive": False,
                }
            )
            == {}
        )

    print("search-verify-guard hook tests passed (7/7).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
