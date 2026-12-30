"""Reproducible local benchmark suite for Partispanya (agent-hub).

Measures real numbers on your own machine with zero external network calls:
1. `hub_read` miss / unchanged cache-hit / unified-diff latency (ms) & token savings
2. `hub_exec` (`compress_output` & `redact_secrets`) latency (ms) & compression savings
3. `raw_store` persist + SQLite FTS5 BM25 search latency (ms)
4. Optional (`--hooks`): Antigravity Python & Codex Node hook cold-start latency (ms)

Usage:
    python scripts/benchmark.py
    python scripts/benchmark.py --hooks
    python scripts/benchmark.py --json
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_hub.cache_read import hub_read_file  # noqa: E402
from agent_hub.exec_filter import compress_output, redact_secrets  # noqa: E402
from agent_hub.raw_store import save_raw, search_raw_bm25  # noqa: E402


def _est_tokens(chars: int) -> int:
    return max(1, round(chars / 4))


def bench_hub_read(runs: int = 20) -> dict[str, Any]:
    """Measure `hub_read_file` miss, cache-hit, and unified-diff latencies and savings."""
    with tempfile.TemporaryDirectory(prefix="agent_hub_read_bench_") as tmp:
        tmp_path = Path(tmp)
        old_home = os.environ.get("AGENT_HUB_HOME")
        old_cwd = Path.cwd()
        os.environ["AGENT_HUB_HOME"] = str(tmp_path / "home")
        try:
            proj = tmp_path / "proj"
            proj.mkdir(parents=True)
            sample = proj / "service.py"
            lines = [
                f"def handler_{i:04d}(payload: dict[str, int]) -> int:\n"
                f"    \"\"\"Process item {i} deterministically.\"\"\"\n"
                f"    return payload.get('v', 0) + {i}\n\n"
                for i in range(1, 26)
            ]
            body = "".join(lines)
            sample.write_text(body, encoding="utf-8")
            os.chdir(proj)

            t0 = time.perf_counter()
            first = hub_read_file(path="service.py", session_id="bench-read", project_root=proj)
            miss_ms = (time.perf_counter() - t0) * 1000.0

            hit_samples: list[float] = []
            second: dict[str, Any] = {}
            for _ in range(runs):
                t_hit = time.perf_counter()
                second = hub_read_file(path="service.py", session_id="bench-read", project_root=proj)
                hit_samples.append((time.perf_counter() - t_hit) * 1000.0)

            lines[12] = (
                "def handler_0013(payload: dict[str, int]) -> int:\n"
                "    \"\"\"Updated handler 13.\"\"\"\n"
                "    return payload.get('v', 0) * 13\n\n"
            )
            sample.write_text("".join(lines), encoding="utf-8")
            t_diff = time.perf_counter()
            diff_res = hub_read_file(path="service.py", session_id="bench-read", project_root=proj)
            diff_ms = (time.perf_counter() - t_diff) * 1000.0

            raw_chars = int(first["raw_chars"])
            cached_chars = int(second["returned_chars"])
            saved_pct = round((1.0 - (cached_chars / raw_chars)) * 100.0, 1) if raw_chars else 0.0
            return {
                "raw_chars": raw_chars,
                "raw_est_tokens": _est_tokens(raw_chars),
                "cached_chars": cached_chars,
                "cached_est_tokens": _est_tokens(cached_chars),
                "savings_pct": saved_pct,
                "cache_hit": bool(second.get("cache_hit")),
                "miss_ms": round(miss_ms, 2),
                "hit_avg_ms": round(sum(hit_samples) / len(hit_samples), 2),
                "diff_ms": round(diff_ms, 2),
                "diff_chars": int(diff_res["returned_chars"]),
            }
        finally:
            os.chdir(old_cwd)
            if old_home is None:
                os.environ.pop("AGENT_HUB_HOME", None)
            else:
                os.environ["AGENT_HUB_HOME"] = old_home


def bench_hub_exec() -> dict[str, Any]:
    """Measure deterministic `compress_output` & `redact_secrets` latency and savings."""
    pip_raw = "\n".join(
        [f"Requirement already satisfied: pkg{i} in .venv/lib/site-packages (1.0.{i})" for i in range(40)]
        + ["Successfully installed demo-pkg-1.2.3"]
    )
    msb_raw = "\n".join(
        [f"src/Module{i}.cs({i},1): warning CS0168: Variable 'x' is declared but never used" for i in range(35)]
        + ["src/Broken.cs(12,4): error CS0103: The name 'foo' does not exist", "    35 Warning(s)", "    1 Error(s)"]
    )
    json_raw = json.dumps(
        {"items": [{"id": i, "name": f"record-{i}", "active": True} for i in range(80)]},
        indent=2,
    )
    big_log = "\n".join(
        f"2026-12-30T01:02:03.123 INFO req 550e8400-e29b-41d4-a716-446655440000 /var/log/app/worker_{i % 20}.py 0xdeadbeef {10000 + i}"
        for i in range(5000)
    )

    cases = [
        ("pip_install", "pip install -r requirements.txt", pip_raw),
        ("dotnet_build", "dotnet build", msb_raw),
        ("json_dump", "cat payload.json", json_raw),
    ]
    total_raw = 0
    total_filtered = 0
    breakdown: dict[str, Any] = {}
    for name, cmd, raw in cases:
        t0 = time.perf_counter()
        filtered = compress_output(cmd, raw)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        r_len = len(raw)
        f_len = len(filtered)
        total_raw += r_len
        total_filtered += f_len
        breakdown[name] = {
            "raw_chars": r_len,
            "filtered_chars": f_len,
            "savings_pct": round((1.0 - (f_len / r_len)) * 100.0, 1) if r_len else 0.0,
            "ms": round(elapsed_ms, 2),
        }

    t_red = time.perf_counter()
    redact_secrets(big_log)
    redact_550kb_ms = (time.perf_counter() - t_red) * 1000.0

    total_pct = round((1.0 - (total_filtered / total_raw)) * 100.0, 1) if total_raw else 0.0
    return {
        "total_raw_chars": total_raw,
        "total_filtered_chars": total_filtered,
        "savings_pct": total_pct,
        "redact_550kb_ms": round(redact_550kb_ms, 2),
        "cases": breakdown,
    }


def bench_raw_store(docs: int = 20) -> dict[str, Any]:
    """Measure `save_raw` indexing throughput and FTS5 BM25 query latency."""
    with tempfile.TemporaryDirectory(prefix="agent_hub_raw_bench_") as tmp:
        old_home = os.environ.get("AGENT_HUB_HOME")
        os.environ["AGENT_HUB_HOME"] = tmp
        try:
            t0 = time.perf_counter()
            for i in range(docs):
                save_raw(
                    f"log entry {i} error timeout connection refused in module_{i}.py\n" * 100,
                    prefix="exec",
                    session_id="bench-raw",
                )
            save_total_ms = (time.perf_counter() - t0) * 1000.0

            t1 = time.perf_counter()
            res = search_raw_bm25("timeout connection", session_id="bench-raw", limit=5)
            search_ms = (time.perf_counter() - t1) * 1000.0
            return {
                "docs": docs,
                "save_total_ms": round(save_total_ms, 2),
                "save_avg_ms": round(save_total_ms / max(1, docs), 2),
                "bm25_search_ms": round(search_ms, 2),
                "engine": str(res.get("engine", "unknown")),
                "hits": int(res.get("match_count", 0)),
            }
        finally:
            if old_home is None:
                os.environ.pop("AGENT_HUB_HOME", None)
            else:
                os.environ["AGENT_HUB_HOME"] = old_home


def bench_hooks(runs: int = 5) -> dict[str, Any]:
    """Measure cold-start latency of Antigravity Python and Codex Node hook adapters."""
    out: dict[str, Any] = {}
    py_hook = REPO_ROOT / "adapters" / "antigravity" / "token_guard.py"
    if py_hook.is_file():
        payload = json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}})
        t0 = time.perf_counter()
        for _ in range(runs):
            subprocess.run([sys.executable, str(py_hook)], input=payload, text=True, capture_output=True)
        out["token_guard_py_avg_ms"] = round((time.perf_counter() - t0) * 1000.0 / runs, 1)

    node_bin = shutil.which("node")
    node_hook = REPO_ROOT / "adapters" / "codex" / "codex-pre-cmd.mjs"
    if node_bin and node_hook.is_file():
        payload = json.dumps({"tool_input": {"command": "git status"}})
        t0 = time.perf_counter()
        for _ in range(runs):
            subprocess.run([node_bin, str(node_hook)], input=payload, text=True, capture_output=True)
        out["codex_pre_cmd_mjs_avg_ms"] = round((time.perf_counter() - t0) * 1000.0 / runs, 1)
    return out


def run_benchmarks(runs: int = 20, include_hooks: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {
        "hub_read_cache": bench_hub_read(runs=runs),
        "hub_exec_filter": bench_hub_exec(),
        "raw_store_fts5": bench_raw_store(),
        "required_model_mb": 0,
        "fixed_mcp_tools": 5,
    }
    if include_hooks:
        result["hook_cold_start"] = bench_hooks()
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Run reproducible local agent-hub benchmarks.")
    parser.add_argument("--runs", type=int, default=20, help="Number of cache-hit iterations (default: 20).")
    parser.add_argument("--hooks", action="store_true", help="Also measure Python/Node hook cold-start latency.")
    parser.add_argument("--json", action="store_true", help="Print JSON output.")
    args = parser.parse_args()

    result = run_benchmarks(runs=max(5, args.runs), include_hooks=bool(args.hooks))
    if args.json:
        print(json.dumps(result, indent=2))
        return 0

    rd = result["hub_read_cache"]
    ex = result["hub_exec_filter"]
    rs = result["raw_store_fts5"]
    print("Partispanya (agent-hub) — Local Benchmark")
    print("=" * 52)
    print(
        f"hub_read cache-hit    : {rd['raw_chars']} -> {rd['cached_chars']} chars "
        f"({rd['savings_pct']:.1f}% saved) | miss={rd['miss_ms']:.2f}ms, hit={rd['hit_avg_ms']:.2f}ms, diff={rd['diff_ms']:.2f}ms"
    )
    print(
        f"hub_exec filter total : {ex['total_raw_chars']} -> {ex['total_filtered_chars']} chars "
        f"({ex['savings_pct']:.1f}% saved) | redact(550KB)={ex['redact_550kb_ms']:.2f}ms"
    )
    for name, c in ex["cases"].items():
        print(
            f"  - {name:<14}    : {c['raw_chars']} -> {c['filtered_chars']} chars "
            f"({c['savings_pct']:.1f}% saved, {c['ms']:.2f}ms)"
        )
    print(
        f"raw_store ({rs['engine']:<6})    : {rs['docs']} docs save={rs['save_total_ms']:.2f}ms "
        f"({rs['save_avg_ms']:.2f}ms/doc) | bm25_search={rs['bm25_search_ms']:.2f}ms ({rs['hits']} hits)"
    )
    if "hook_cold_start" in result:
        hk = result["hook_cold_start"]
        for k, v in hk.items():
            print(f"hook cold-start       : {k} = {v:.1f}ms")
    print(f"Required local model  : {result['required_model_mb']} MB")
    print(f"Fixed MCP tools       : {result['fixed_mcp_tools']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
