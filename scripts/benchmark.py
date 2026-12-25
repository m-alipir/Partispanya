"""Reproducible local benchmark suite for Partispanya (agent-hub).

Measures real numbers on your own machine with zero external network calls:
1. `signal_native` task routing average latency (ms)
2. `hub_read` unchanged-file re-read compression (raw vs hash-ref chars & tokens)
3. `hub_exec` (`exec_filter.compress_output`) compression on realistic pip/build/JSON logs
4. Required local model size (0 MB) and fixed MCP tool count (5)

Usage:
    python scripts/benchmark.py
    python scripts/benchmark.py --json
"""

from __future__ import annotations

import argparse
import json
import os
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
from agent_hub.decision_router import classify_task  # noqa: E402
from agent_hub.exec_filter import compress_output  # noqa: E402


def _est_tokens(chars: int) -> int:
    return max(1, round(chars / 4))


def bench_router(runs: int = 100) -> dict[str, Any]:
    """Measure warm `signal_native` routing latency in an isolated temp project."""
    with tempfile.TemporaryDirectory(prefix="agent_hub_bench_") as tmp:
        tmp_path = Path(tmp)
        old_home = os.environ.get("AGENT_HUB_HOME")
        os.environ["AGENT_HUB_HOME"] = str(tmp_path / "home")
        try:
            proj = tmp_path / "proj"
            (proj / ".agent-hub").mkdir(parents=True)
            prompt = "decision_router.py dosyasini kontrol et, fixleme sadece raporla"
            # Warmup
            classify_task(prompt, project_root=proj)
            samples: list[float] = []
            for _ in range(runs):
                t0 = time.perf_counter()
                res = classify_task(prompt, project_root=proj)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                samples.append(elapsed_ms)
            assert res["routing_mode"] == "signal_native"
            return {
                "runs": runs,
                "avg_ms": round(sum(samples) / len(samples), 3),
                "min_ms": round(min(samples), 3),
                "max_ms": round(max(samples), 3),
                "routing_mode": res["routing_mode"],
            }
        finally:
            if old_home is None:
                os.environ.pop("AGENT_HUB_HOME", None)
            else:
                os.environ["AGENT_HUB_HOME"] = old_home


def bench_hub_read() -> dict[str, Any]:
    """Measure `hub_read_file` unchanged re-read cache-hit savings."""
    with tempfile.TemporaryDirectory(prefix="agent_hub_read_bench_") as tmp:
        tmp_path = Path(tmp)
        old_home = os.environ.get("AGENT_HUB_HOME")
        old_cwd = Path.cwd()
        os.environ["AGENT_HUB_HOME"] = str(tmp_path / "home")
        try:
            proj = tmp_path / "proj"
            proj.mkdir(parents=True)
            sample = proj / "service.py"
            body = "".join(
                f"def handler_{i:02d}(payload: dict[str, int]) -> int:\n"
                f"    \"\"\"Process item {i} deterministically.\"\"\"\n"
                f"    return payload.get('v', 0) + {i}\n\n"
                for i in range(1, 51)
            )
            sample.write_text(body, encoding="utf-8")
            os.chdir(proj)
            first = hub_read_file(path="service.py", session_id="bench-read")
            second = hub_read_file(path="service.py", session_id="bench-read")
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
            }
        finally:
            os.chdir(old_cwd)
            if old_home is None:
                os.environ.pop("AGENT_HUB_HOME", None)
            else:
                os.environ["AGENT_HUB_HOME"] = old_home


def bench_hub_exec() -> dict[str, Any]:
    """Measure deterministic `compress_output` savings across pip, build, and JSON outputs."""
    pip_raw = "\n".join(
        [f"Requirement already satisfied: pkg{i} in .venv/lib/site-packages (1.0.{i})" for i in range(40)]
        + ["Successfully installed demo-pkg-1.2.3"]
    )
    msb_raw = "\n".join(
        [f"src/Module{i}.cs({i},1): warning CS0168: Variable 'x' is declared but never used" for i in range(35)]
        + ["src/Broken.cs(12,4): error CS0103: The name 'foo' does not exist", "    35 Warning(s)", "    1 Error(s)"]
    )
    json_raw = json.dumps({"items": [{"id": i, "name": f"record-{i}", "active": True} for i in range(80)]}, indent=2)

    cases = [
        ("pip_install", "pip install -r requirements.txt", pip_raw),
        ("dotnet_build", "dotnet build", msb_raw),
        ("json_dump", "cat payload.json", json_raw),
    ]
    total_raw = 0
    total_filtered = 0
    breakdown: dict[str, Any] = {}
    for name, cmd, raw in cases:
        filtered = compress_output(cmd, raw)
        r_len = len(raw)
        f_len = len(filtered)
        total_raw += r_len
        total_filtered += f_len
        breakdown[name] = {
            "raw_chars": r_len,
            "filtered_chars": f_len,
            "savings_pct": round((1.0 - (f_len / r_len)) * 100.0, 1) if r_len else 0.0,
        }
    total_pct = round((1.0 - (total_filtered / total_raw)) * 100.0, 1) if total_raw else 0.0
    return {
        "total_raw_chars": total_raw,
        "total_filtered_chars": total_filtered,
        "savings_pct": total_pct,
        "cases": breakdown,
    }


def run_benchmarks(runs: int = 100) -> dict[str, Any]:
    return {
        "router_signal_native": bench_router(runs=runs),
        "hub_read_cache": bench_hub_read(),
        "hub_exec_filter": bench_hub_exec(),
        "required_model_mb": 0,
        "fixed_mcp_tools": 5,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run reproducible local agent-hub benchmarks.")
    parser.add_argument("--runs", type=int, default=100, help="Number of routing iterations (default: 100).")
    parser.add_argument("--json", action="store_true", help="Print JSON output.")
    args = parser.parse_args()

    result = run_benchmarks(runs=max(10, args.runs))
    if args.json:
        print(json.dumps(result, indent=2))
        return 0

    r = result["router_signal_native"]
    rd = result["hub_read_cache"]
    ex = result["hub_exec_filter"]
    print("Partispanya (agent-hub) — Local Benchmark")
    print("=" * 48)
    print(f"signal_native routing : {r['avg_ms']:.3f} ms avg (min={r['min_ms']:.3f}, max={r['max_ms']:.3f}, runs={r['runs']})")
    print(f"hub_read cache-hit    : {rd['raw_chars']} -> {rd['cached_chars']} chars ({rd['savings_pct']:.1f}% saved)")
    print(f"hub_exec filter total : {ex['total_raw_chars']} -> {ex['total_filtered_chars']} chars ({ex['savings_pct']:.1f}% saved)")
    for name, c in ex["cases"].items():
        print(f"  - {name:<14}    : {c['raw_chars']} -> {c['filtered_chars']} chars ({c['savings_pct']:.1f}% saved)")
    print(f"Required local model  : {result['required_model_mb']} MB")
    print(f"Fixed MCP tools       : {result['fixed_mcp_tools']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
