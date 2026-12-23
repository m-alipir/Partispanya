"""Partispanya (agent-hub) CLI: `hub init`, `hub stats`, `hub doctor`."""

from __future__ import annotations

import argparse
import difflib
import json
import shutil
import sys
from pathlib import Path
from typing import Sequence

from agent_hub.config import (
    MANIFEST_FILENAME,
    PROJECT_HUB_DIR,
    get_hooks_log_path,
    get_hub_home,
    get_raw_dir,
    get_telemetry_log_path,
    load_project_config,
)
from agent_hub.project_graph import init_project
from agent_hub.telemetry import summarize_telemetry


def _repo_adapters_dir() -> Path:
    """Locate the bundled adapters/ directory relative to this package or CWD."""
    pkg_root = Path(__file__).resolve().parents[2]
    candidate = pkg_root / "adapters"
    if candidate.is_dir():
        return candidate
    return Path.cwd() / "adapters"


def _cmd_init(args: argparse.Namespace) -> int:
    result = init_project(root=args.root, archive_bloat=args.archive_bloat)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    print(f"Initialized agent-hub in: {result['root']}")
    print(f"  Tier: {result['tier']} (source files: {result['source_file_count']}, game: {result['is_game_project']})")
    limits = result["limits"]
    print(
        f"  Limits: read={limits['read_max_lines']} lines | "
        f"exec={limits['exec_max_chars']} chars | search={limits['search_max_chars']} chars"
    )
    if result.get("created"):
        print(f"  Created: {', '.join(result['created'])}")
    if result.get("archived_bloat"):
        print(f"  Archived bloat: {', '.join(result['archived_bloat'])}")
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    summary = summarize_telemetry()
    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0

    print("agent-hub Telemetry & Hook Stats")
    print("-" * 40)
    print(f"Total MCP calls   : {summary.get('total_calls', 0)}")
    print(f"Raw chars         : {summary.get('total_raw_chars', 0):,}")
    print(f"Returned chars    : {summary.get('total_returned_chars', 0):,}")
    print(f"Saved chars       : {summary.get('total_saved_chars', 0):,} (~{summary.get('estimated_saved_tokens', 0):,} tokens)")
    rate = float(summary.get("cache_hit_rate", 0.0)) * 100.0
    print(f"Cache hit rate    : {rate:.1f}%")
    print(f"Hook events       : {summary.get('hook_events', 0)} ({summary.get('hook_decisions', {})})")
    by_tool = summary.get("by_tool") or {}
    if by_tool:
        print("\nBy tool:")
        for tool_name, stats in sorted(by_tool.items()):
            print(
                f"  - {tool_name}: calls={stats.get('calls', 0)}, "
                f"saved={stats.get('saved_chars', 0):,} chars"
            )
    return 0


def _diff_files(src: Path, dst: Path) -> str:
    if not src.is_file():
        return f"[MISSING TEMPLATE] {src}"
    if not dst.is_file():
        return f"[NOT INSTALLED] {dst} (template available at {src})"
    src_lines = src.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    dst_lines = dst.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    diff = list(
        difflib.unified_diff(
            dst_lines,
            src_lines,
            fromfile=str(dst),
            tofile=str(src),
            n=2,
        )
    )
    return "".join(diff) if diff else "[UP TO DATE]"


def _cmd_doctor(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    cfg = load_project_config(root)
    adapters_dir = _repo_adapters_dir()
    hub_home = get_hub_home()
    hooks_log = get_hooks_log_path()
    telemetry_log = get_telemetry_log_path()
    manifest_path = root / PROJECT_HUB_DIR / MANIFEST_FILENAME

    codex_dir = Path.home() / ".codex" / "hooks"
    codex_files = ["codex-pre-cmd.mjs", "guard-rules.mjs"]
    ag_template = adapters_dir / "antigravity" / "token_guard.py"

    checks = {
        "python": sys.version.split()[0],
        "rtk": shutil.which("rtk") or "missing (fallback active)",
        "rg": shutil.which("rg") or "missing (stdlib fallback active)",
        "graphify": shutil.which("graphify") or "missing (graph.json fallback active)",
        "hub_home": str(hub_home),
        "raw_dir_exists": get_raw_dir().is_dir(),
        "hooks_log_exists": hooks_log.is_file(),
        "telemetry_log_exists": telemetry_log.is_file(),
        "project_manifest": str(manifest_path) if manifest_path.is_file() else "not initialized (run `hub init`)",
        "project_tier": cfg.tier,
        "adapters_dir": str(adapters_dir),
        "antigravity_template_ready": ag_template.is_file(),
    }

    if args.install:
        codex_dir.mkdir(parents=True, exist_ok=True)
        for fname in codex_files:
            src = adapters_dir / "codex" / fname
            if src.is_file():
                shutil.copy2(src, codex_dir / fname)
        print(f"Installed Codex hook templates into: {codex_dir}")
        print(f"Antigravity template ready at: {ag_template} (apply manually per hooks.md)")

    if args.json:
        print(json.dumps(checks, indent=2, ensure_ascii=False))
        return 0

    print("agent-hub Doctor")
    print("-" * 40)
    for k, v in checks.items():
        print(f"  {k:28s}: {v}")

    print("\nCodex hook template status (read-only):")
    for fname in codex_files:
        src = adapters_dir / "codex" / fname
        dst = codex_dir / fname
        if args.diff:
            print(f"--- {fname} ---")
            print(_diff_files(src, dst))
        else:
            status = "UP TO DATE" if _diff_files(src, dst) == "[UP TO DATE]" else "DIFFERS / NOT INSTALLED"
            print(f"  {fname:28s}: {status}")

    print(f"\nAntigravity hook template: {ag_template} ({'OK' if ag_template.is_file() else 'MISSING'})")
    print("Note: Global ~/.codex, ~/.gemini, and AGENTS.md are never modified unless --install is explicitly passed.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hub",
        description="Partispanya (agent-hub) CLI — token-bleed control, project scaffolding, and diagnostics.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize .agent-hub/ scaffold and auto-detect project tier.")
    p_init.add_argument("--root", default=".", help="Project root directory (default: current directory).")
    p_init.add_argument(
        "--archive-bloat",
        action="store_true",
        help="Archive >200-line CLAUDE.md into .agent-hub/docs/legacy-instructions.md (never touches AGENTS.md).",
    )
    p_init.add_argument("--json", action="store_true", help="Output result as JSON.")
    p_init.set_defaults(func=_cmd_init)

    p_stats = sub.add_parser("stats", help="Show token savings and hook telemetry summary.")
    p_stats.add_argument("--json", action="store_true", help="Output summary as JSON.")
    p_stats.set_defaults(func=_cmd_stats)

    p_doc = sub.add_parser("doctor", help="Diagnose binaries, telemetry logs, and hook adapter templates.")
    p_doc.add_argument("--root", default=".", help="Project root directory (default: current directory).")
    p_doc.add_argument("--diff", action="store_true", help="Show unified diff between adapter templates and ~/.codex/hooks/.")
    p_doc.add_argument("--install", action="store_true", help="Explicitly copy Codex hook templates into ~/.codex/hooks/.")
    p_doc.add_argument("--json", action="store_true", help="Output diagnostics as JSON.")
    p_doc.set_defaults(func=_cmd_doctor)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
