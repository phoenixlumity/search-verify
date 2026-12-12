#!/usr/bin/env python3
"""Safe, cross-platform one-click installer for search-verify skill & trigger rule.

Security & safety guarantees:
- Uses Python standard library only; makes zero network requests and zero shell=True calls.
- Never runs destructive directory deletion (no rmtree). Only copies explicit allowlisted files.
- Refuses to overwrite an existing installation unless --force is explicitly passed.
- Supports --dry-run to preview all filesystem changes before touching disk.
- Appends trigger rule idempotently without overwriting existing GEMINI.md / AGENTS.md content.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

SKILL_FILES = (
    "SKILL.md",
    "references/source-tiers-and-traps.md",
    "cases/regression_cases.json",
    "scripts/fetch_and_extract.py",
    "scripts/verify_evidence.py",
    "scripts/sync_skill.ps1",
)

GUARD_PLUGIN_FILES = (
    "plugin.json",
    "rules/AGENTS.md",
    "scripts/search_verify_guard.py",
)

RULE_MARKER = "检索核验触发规范"


def validate_skill_dest(dest: Path) -> Path:
    resolved = dest.resolve()
    if resolved.name != "search-verify" or resolved.parent == resolved:
        raise ValueError(f"Unsafe target path rejected: {resolved}")
    return resolved


def install_skill(
    source_root: Path,
    dest_root: Path,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> list[str]:
    dest_root = validate_skill_dest(dest_root)
    actions: list[str] = []

    if dest_root.exists() and any(dest_root.iterdir()) and not force:
        raise FileExistsError(
            f"Target already exists and is non-empty: {dest_root}\n"
            "Re-run with --force to update allowlisted skill files (unrelated user files will be preserved)."
        )

    for rel in SKILL_FILES:
        src = source_root / rel
        if not src.is_file():
            raise FileNotFoundError(f"Missing expected source file: {src}")
        dst = dest_root / rel
        actions.append(f"COPY {rel} -> {dst}")
        if not dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    return actions


def inject_trigger_rule(
    source_root: Path,
    rule_file: Path,
    *,
    dry_run: bool = False,
) -> str:
    snippet_path = source_root / "rules" / "trigger-rule.md"
    snippet = snippet_path.read_text(encoding="utf-8").strip()

    if rule_file.exists():
        existing = rule_file.read_text(encoding="utf-8")
        if RULE_MARKER in existing or ".agents/skills/search-verify" in existing:
            return f"SKIP rule injection (already present in {rule_file})"
        prefix = "\n\n" if existing and not existing.endswith("\n\n") else ("\n" if existing and not existing.endswith("\n") else "")
        new_content = existing + prefix + snippet + "\n"
        action = f"APPEND trigger rule -> {rule_file}"
    else:
        new_content = snippet + "\n"
        action = f"CREATE {rule_file} with trigger rule"

    if not dry_run:
        rule_file.parent.mkdir(parents=True, exist_ok=True)
        rule_file.write_text(new_content, encoding="utf-8")

    return action


def install_guard_plugin(
    source_root: Path,
    dest_root: Path,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> list[str]:
    resolved = dest_root.resolve()
    if resolved.name != "search-verify-guard" or resolved.parent == resolved:
        raise ValueError(f"Unsafe guard plugin target path rejected: {resolved}")

    actions: list[str] = []
    if resolved.exists() and any(resolved.iterdir()) and not force:
        raise FileExistsError(
            f"Guard plugin already exists and is non-empty: {resolved}\n"
            "Re-run with --force to update allowlisted plugin files."
        )

    plugin_src = source_root / "plugin" / "search-verify-guard"
    for rel in GUARD_PLUGIN_FILES:
        src = plugin_src / rel
        if not src.is_file():
            raise FileNotFoundError(f"Missing expected guard plugin file: {src}")
        dst = resolved / rel
        actions.append(f"COPY plugin/{rel} -> {dst}")
        if not dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    hooks_src = plugin_src / "hooks.json"
    hooks_dst = resolved / "hooks.json"
    actions.append(f"RENDER plugin/hooks.json (python={sys.executable}) -> {hooks_dst}")
    if not dry_run:
        hooks_data = json.loads(hooks_src.read_text(encoding="utf-8"))
        py_cmd = f'"{sys.executable}" scripts/search_verify_guard.py'
        guard_cfg = hooks_data.get("search-verify-guard", {})
        for group in guard_cfg.get("PostToolUse", []):
            for h in group.get("hooks", []):
                h["command"] = py_cmd
        for event in ("PreInvocation", "Stop"):
            for h in guard_cfg.get(event, []):
                h["command"] = py_cmd
        hooks_dst.parent.mkdir(parents=True, exist_ok=True)
        hooks_dst.write_text(json.dumps(hooks_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return actions


def run_self_check(skill_dir: Path) -> None:
    verifier = skill_dir / "scripts" / "verify_evidence.py"
    cases = skill_dir / "cases" / "regression_cases.json"
    proc = subprocess.run(
        [sys.executable, str(verifier), "--run-cases", str(cases)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Post-install self-check failed:\n{proc.stdout}\n{proc.stderr}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Safe one-click local installer for search-verify skill."
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        default=Path.cwd(),
        help="Target workspace root (default: current working directory).",
    )
    parser.add_argument(
        "--global",
        dest="install_global",
        action="store_true",
        help="Also install to user global skill dir (~/.gemini/config/skills/search-verify).",
    )
    parser.add_argument(
        "--only-global",
        action="store_true",
        help="Install only to user global skill dir, skipping workspace installation.",
    )
    parser.add_argument(
        "--with-rule",
        choices=("GEMINI.md", "AGENTS.md"),
        default=None,
        help="Safely append the trigger rule to workspace GEMINI.md or AGENTS.md if not already present.",
    )
    parser.add_argument(
        "--with-guard",
        action="store_true",
        help="Install global lifecycle hook plugin (~/.gemini/config/plugins/search-verify-guard) for automatic enforcement.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite allowlisted skill files if target directory already exists (never deletes extra files).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview planned operations without modifying any files.",
    )
    parser.add_argument(
        "--skip-verify",
        action="store_true",
        help="Skip post-install regression self-check.",
    )

    args = parser.parse_args()
    source_root = Path(__file__).resolve().parent

    targets: list[Path] = []
    if not args.only_global:
        targets.append(args.workspace.resolve() / ".agents" / "skills" / "search-verify")
    if args.install_global or args.only_global:
        targets.append(Path.home() / ".gemini" / "config" / "skills" / "search-verify")

    try:
        all_actions: list[str] = []
        for dest in targets:
            all_actions.extend(
                install_skill(source_root, dest, force=args.force, dry_run=args.dry_run)
            )

        if args.with_rule and not args.only_global:
            rule_path = args.workspace.resolve() / args.with_rule
            all_actions.append(
                inject_trigger_rule(source_root, rule_path, dry_run=args.dry_run)
            )

        if args.with_guard:
            guard_dest = Path.home() / ".gemini" / "config" / "plugins" / "search-verify-guard"
            all_actions.extend(
                install_guard_plugin(source_root, guard_dest, force=args.force, dry_run=args.dry_run)
            )

        prefix = "[DRY-RUN] " if args.dry_run else ""
        for act in all_actions:
            print(f"{prefix}{act}")

        if not args.dry_run and not args.skip_verify and targets:
            run_self_check(targets[0])
            print(f"Self-check passed: {targets[0]}")

    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
