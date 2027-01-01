"""Execution and search output filtering adapted from _references/rtk."""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from agent_hub.config import (
    IGNORED_DIRS,
    format_truncation_notice,
    is_binary_file,
    load_project_config,
)

# Adapted from _references/rtk/text/src/lib.rs (`strip_ansi`).
# Also strips OSC sequences so terminal hyperlinks/titles do not leak into context.
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

# Adapted from _references/rtk/src/cmds/system/log_cmd.rs (`analyze_logs`).
_TIMESTAMP_RE = re.compile(r"^\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}[.,]?\d*\s*")
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")
_NUM_RE = re.compile(r"\b\d{4,}\b")
_PATH_RE = re.compile(r"/[\w./\-]+")

# Adapted from _references/rtk/src/cmds/python/pytest_cmd.rs.
_PYTEST_SUMMARY_RE = re.compile(
    r"^(?:=+\s*)?\d+ [^,\r\n=]+?(?:, \d+ [^,\r\n=]+?)* in \d+(?:\.\d+)?(?:s| seconds)"
    r"(?: \((?:\d+ days?, )?\d+:\d{2}:\d{2}\))?(?:\s*=+)?$"
)
_PYTEST_BLOCK_HEADER_RE = re.compile(r"^_{3,}\s+.+\s+_{3,}$")

# Adapted from _references/rtk/src/cmds/git/git_cmd.rs (`compact_diff`).
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")

# Search output line parser: `path:line:text` (handles Windows drive letters like `C:\foo.py:12:bar`).
_SEARCH_LINE_RE = re.compile(r"^((?:[A-Za-z]:[\\/])?[^:\r\n]+):(\d+):(.*)$")

# Shell metacharacters that indicate compound commands unsuitable for direct `rtk <argv>` wrapping.
_SHELL_META_RE = re.compile(r"[|&;><\n`]")

_MAX_HUNK_LINES = 100
_MAX_DIFF_LINES = 300
_MAX_LEADING_CONTEXT = 3
_MAX_LOG_ERRORS = 12
_MAX_LOG_WARNS = 5
_MAX_OTHER_EXAMPLES = 7
_MAX_FAILURE_BLOCKS = 12
_MAX_FAILURE_LINES = 12
_BINARY_SAMPLE_BYTES = 8192
_MAX_RAW_SAVE_CHARS = 2 * 1024 * 1024
_MIN_EXEC_TIMEOUT_SEC = 1
_MAX_EXEC_TIMEOUT_SEC = 600
_DEFAULT_EXEC_TIMEOUT_SEC = 120

# Secret redaction patterns for stdout/stderr and raw_store persistence.
_BEARER_SECRET_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]+")
_SK_SECRET_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")
_GHP_SECRET_RE = re.compile(r"\bghp_[A-Za-z0-9]{20,}")
_AKIA_SECRET_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
_KV_SECRET_RE = re.compile(r"""(?i)(api_key|secret|password|token)(\s*[:=]\s*)([^\s"']+)""")
_COMBINED_SECRET_RE = re.compile(
    r"(?P<bearer>(?i:\bBearer\s+))[A-Za-z0-9._~+/=-]+"
    r"|(?P<kv>(?i:api_key|secret|password|token)\s*[:=]\s*)[^\s\"']+"
    r"|\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}\b)"
)


def _redact_secret_match(match: re.Match[str]) -> str:
    prefix = match.group("bearer") or match.group("kv")
    if prefix:
        return f"{prefix}[REDACTED]"
    return "[REDACTED]"


def redact_secrets(text: str) -> str:
    """Mask bearer tokens, API keys, and credential assignments with [REDACTED]."""
    if not text:
        return text
    return _COMBINED_SECRET_RE.sub(_redact_secret_match, text)


def strip_ansi(text: str) -> str:
    """Remove ANSI CSI and OSC escape sequences from command output."""
    if "\x1b" not in text:
        return text
    cleaned = _ANSI_OSC_RE.sub("", text)
    return _ANSI_CSI_RE.sub("", cleaned)


def is_binary_output(data: bytes) -> bool:
    """Heuristically detect binary stdout/file content while allowing ANSI escapes."""
    if not data:
        return False
    sample = data[:_BINARY_SAMPLE_BYTES]
    if b"\x00" in sample:
        return True

    # Count non-text ASCII control bytes (excluding \t, \n, \r, \x1b ESC).
    control_bytes = sum(
        1
        for b in sample
        if b < 0x09 or (0x0E <= b <= 0x1A) or (0x1C <= b <= 0x1F)
    )
    if control_bytes / len(sample) > 0.10:
        return True

    try:
        sample.decode("utf-8")
    except UnicodeDecodeError:
        # Allow a partial multibyte sequence truncated at the sample boundary.
        try:
            sample[:-3].decode("utf-8")
        except UnicodeDecodeError:
            return True
    return False


def _truncate_chars(line: str, max_len: int) -> str:
    if len(line) <= max_len:
        return line
    if max_len < 3:
        return "..."
    return f"{line[: max_len - 3]}..."


def _normalize_log_line(line: str) -> str:
    """Normalize dynamic tokens for log deduplication (adapted from rtk log_cmd.rs)."""
    s = _TIMESTAMP_RE.sub("", line)
    s = _UUID_RE.sub("<UUID>", s)
    s = _HEX_RE.sub("<HEX>", s)
    s = _NUM_RE.sub("<N>", s)
    s = _PATH_RE.sub("<PATH>", s)
    return " ".join(s.split())


def _never_worse(original: str, filtered: str) -> str:
    """Guard against expansion: return original when filtered output is not shorter."""
    if not filtered:
        return original
    return filtered if len(filtered) <= len(original) else original


def _diff_header_path(line: str) -> str:
    """Extract display path from a `diff --git a/x b/y` header."""
    parts = line.split()
    if len(parts) >= 4 and parts[3].startswith("b/"):
        return parts[3][2:]
    if len(parts) >= 3:
        return parts[-1]
    return line


def _compact_git_diff(diff: str, max_lines: int = _MAX_DIFF_LINES) -> str:
    """Compact unified git diff (adapted from rtk `git_cmd::compact_diff`)."""
    if not diff.strip():
        return diff

    result: list[str] = []
    current_file = ""
    added = 0
    removed = 0
    in_hunk = False
    hunk_shown = 0
    skipped_add = 0
    skipped_del = 0
    leading_context: list[str] = []
    leading_context_total = 0
    leading_context_cap = max(max_lines // 10, 1)
    was_truncated = False

    def flush_leading() -> None:
        nonlocal leading_context_total
        if not leading_context:
            return
        remaining = leading_context_cap - leading_context_total
        if remaining <= 0:
            leading_context.clear()
            return
        to_emit = leading_context[-remaining:]
        result.extend(to_emit)
        leading_context_total += len(to_emit)
        leading_context.clear()

    def flush_skipped() -> None:
        nonlocal skipped_add, skipped_del, was_truncated
        if skipped_add or skipped_del:
            result.append(f"  ... ({skipped_del} del, {skipped_add} add skipped in hunk)")
            skipped_add = 0
            skipped_del = 0
            was_truncated = True

    for line in diff.splitlines():
        if line.startswith("diff --"):
            flush_leading()
            flush_skipped()
            if current_file and (added or removed):
                result.append(f"  +{added} -{removed}")
            current_file = _diff_header_path(line)
            result.append(f"\n{current_file}" if result else current_file)
            added = 0
            removed = 0
            in_hunk = False
            hunk_shown = 0
        elif _HUNK_HEADER_RE.match(line):
            flush_leading()
            flush_skipped()
            in_hunk = True
            hunk_shown = 0
            result.append(line)
        elif in_hunk:
            if line.startswith("\\"):
                continue
            is_add = line.startswith("+")
            is_del = line.startswith("-")
            if is_add or is_del:
                if is_add:
                    added += 1
                if is_del:
                    removed += 1
                if hunk_shown < _MAX_HUNK_LINES:
                    flush_leading()
                    result.append(line)
                    hunk_shown += 1
                elif is_del:
                    skipped_del += 1
                else:
                    skipped_add += 1
                leading_context.clear()
            elif hunk_shown > 0:
                if hunk_shown < _MAX_HUNK_LINES:
                    result.append(line)
                    hunk_shown += 1
            elif leading_context_total < leading_context_cap:
                if len(leading_context) == _MAX_LEADING_CONTEXT:
                    leading_context.pop(0)
                leading_context.append(line)

        if len(result) - leading_context_total >= max_lines:
            result.append("... (more changes truncated)")
            was_truncated = True
            break

    flush_leading()
    flush_skipped()
    if current_file and (added or removed):
        result.append(f"  +{added} -{removed}")
    if was_truncated:
        result.append("[full diff: run with bypass_filter=True]")

    return _never_worse(diff, "\n".join(result).strip())


def _compact_git_status(output: str) -> str:
    """Compact git status output (adapted from rtk `git_cmd::format_status_inner`)."""
    lines = [ln for ln in output.splitlines() if ln.strip()]
    if not lines:
        return "Clean working tree"

    # Porcelain format detection: branch line `## ...` or short status `XY path`.
    is_porcelain = lines[0].startswith("## ") or all(
        len(ln) >= 3 and ln[2] == " " and ln[:2].strip() != ""
        for ln in lines[: min(len(lines), 10)]
    )
    if is_porcelain:
        out: list[str] = []
        if lines[0].startswith("## "):
            out.append(f"* {lines[0][3:]}")
            rest = lines[1:]
        else:
            rest = lines
        out.extend(rest)
        if lines[0].startswith("## ") and not rest:
            out.append("clean — nothing to commit")
        return "\n".join(out)

    # Verbose `git status`: drop instructional hint lines.
    kept: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith('(use "git ') or stripped.startswith("no changes added to commit"):
            continue
        kept.append(line.rstrip())
    return _never_worse(output, "\n".join(kept))


def _compact_git_log(output: str) -> str:
    """Compact verbose git log entries into single-line summaries when recognizable."""
    if "commit " not in output:
        return output
    entries: list[str] = []
    sha = ""
    date = ""
    subject = ""
    for line in output.splitlines():
        if line.startswith("commit "):
            if sha:
                entries.append(f"{sha} {date} {subject}".strip())
            parts = line.split()
            sha = parts[1][:8] if len(parts) > 1 else ""
            date = ""
            subject = ""
        elif line.startswith("Date:"):
            date = line[5:].strip()
        elif line.startswith(("Author:", "Merge:")):
            continue
        elif line.strip() and not subject:
            subject = line.strip()
    if sha:
        entries.append(f"{sha} {date} {subject}".strip())
    if not entries:
        return output
    return _never_worse(output, "\n".join(entries))


def _filter_pytest_output(output: str) -> str:
    """Filter pytest output to failures, summary lines, and counts (adapted from rtk pytest_cmd.rs)."""
    state = "header"
    failures: list[str] = []
    current_failure: list[str] = []
    summary_lines: list[str] = []
    xfail_lines: list[str] = []
    final_summary = ""

    def flush_failure() -> None:
        if current_failure:
            block = current_failure[:_MAX_FAILURE_LINES]
            if len(current_failure) > _MAX_FAILURE_LINES:
                block.append(f"  ... ({len(current_failure) - _MAX_FAILURE_LINES} more lines)")
            failures.append("\n".join(block))
            current_failure.clear()

    for line in output.splitlines():
        trimmed = line.strip()
        if trimmed.startswith("===") and "test session starts" in trimmed:
            state = "header"
            continue
        if trimmed.startswith("===") and ("FAILURES" in trimmed or "ERRORS" in trimmed):
            flush_failure()
            state = "failures"
            continue
        if trimmed.startswith("===") and "short test summary" in trimmed:
            flush_failure()
            state = "summary"
            continue
        if trimmed.startswith("===") and "warnings summary" in trimmed:
            flush_failure()
            state = "warnings"
            continue
        if _PYTEST_SUMMARY_RE.match(trimmed):
            final_summary = trimmed
            continue

        if state == "failures":
            if _PYTEST_BLOCK_HEADER_RE.match(trimmed):
                flush_failure()
                current_failure.append(trimmed)
            elif trimmed and not trimmed.startswith("==="):
                current_failure.append(line.rstrip())
        elif state == "summary":
            if trimmed.startswith(("FAILED", "ERROR")):
                summary_lines.append(trimmed)
            elif trimmed.startswith(("XFAIL", "XPASS")):
                xfail_lines.append(trimmed)

    flush_failure()

    if not final_summary and not failures and not summary_lines:
        return output

    parts: list[str] = []
    if final_summary:
        parts.append(final_summary)
    for block in failures[:_MAX_FAILURE_BLOCKS]:
        parts.append(block)
    if len(failures) > _MAX_FAILURE_BLOCKS:
        parts.append(f"... +{len(failures) - _MAX_FAILURE_BLOCKS} more failure blocks")
    for line in summary_lines[:_MAX_FAILURE_BLOCKS]:
        parts.append(line)
    for line in xfail_lines[:5]:
        parts.append(line)
    return _never_worse(output, "\n".join(parts))


def _filter_generic_test_output(output: str) -> str:
    """Keep failures and summary lines for non-pytest test runners."""
    lines = output.splitlines()
    keep: list[str] = []
    signal_tokens = (
        "fail",
        "error",
        "assert",
        "exception",
        "traceback",
        "panic",
        "passed",
        "skipped",
        "test result:",
        "tests:",
        "summary",
        "duration",
    )
    for line in lines:
        lower = line.lower()
        stripped = line.strip()
        if not stripped:
            continue
        if any(tok in lower for tok in signal_tokens) or stripped.startswith(("---", "===", "at ")):
            keep.append(line.rstrip())
    if not keep:
        return output
    return _never_worse(output, "\n".join(keep))


def _analyze_logs(content: str) -> str:
    """Deduplicate build/log lines by normalized pattern (adapted from rtk log_cmd.rs)."""
    error_counts: dict[str, int] = {}
    error_samples: dict[str, str] = {}
    warn_counts: dict[str, int] = {}
    warn_samples: dict[str, str] = {}
    info_count = 0
    unclassified_count = 0
    examples: list[str] = []

    error_markers = ("error", "fatal", "panic", "critical", "alert", "emerg", "severe")
    warn_markers = ("warn", "notice")

    for line in content.splitlines():
        lower = line.lower()
        normalized = _normalize_log_line(line)

        if any(m in lower for m in error_markers):
            error_counts[normalized] = error_counts.get(normalized, 0) + 1
            error_samples.setdefault(normalized, line.strip())
        elif any(m in lower for m in warn_markers):
            warn_counts[normalized] = warn_counts.get(normalized, 0) + 1
            warn_samples.setdefault(normalized, line.strip())
        elif "info" in lower:
            info_count += 1
        elif line.strip():
            unclassified_count += 1
            stripped = line.strip()
            if len(examples) < _MAX_OTHER_EXAMPLES and stripped not in examples:
                examples.append(stripped)

    total_errors = sum(error_counts.values())
    total_warns = sum(warn_counts.values())
    out: list[str] = [
        "Log Summary",
        f"   [error] {total_errors} errors ({len(error_counts)} unique)",
        f"   [warn] {total_warns} warnings ({len(warn_counts)} unique)",
        f"   [info] {info_count} info messages",
    ]
    if unclassified_count:
        unit = "line" if unclassified_count == 1 else "lines"
        out.append(f"   [other] {unclassified_count} unclassified {unit}")
        for ex in examples:
            out.append(f"      {_truncate_chars(ex, 120)}")

    if error_counts:
        out.append("")
        out.append("[ERRORS]")
        sorted_errors = sorted(error_counts.items(), key=lambda kv: kv[1], reverse=True)
        for norm, count in sorted_errors[:_MAX_LOG_ERRORS]:
            sample = _truncate_chars(error_samples[norm], 140)
            if count > 1:
                out.append(f"   [×{count}] {sample}")
            else:
                out.append(f"   {sample}")
        if len(sorted_errors) > _MAX_LOG_ERRORS:
            out.append(f"   ... +{len(sorted_errors) - _MAX_LOG_ERRORS} more unique errors")

    if warn_counts:
        out.append("")
        out.append("[WARNINGS]")
        sorted_warns = sorted(warn_counts.items(), key=lambda kv: kv[1], reverse=True)
        for norm, count in sorted_warns[:_MAX_LOG_WARNS]:
            sample = _truncate_chars(warn_samples[norm], 140)
            if count > 1:
                out.append(f"   [×{count}] {sample}")
            else:
                out.append(f"   {sample}")
        if len(sorted_warns) > _MAX_LOG_WARNS:
            out.append(f"   ... +{len(sorted_warns) - _MAX_LOG_WARNS} more unique warnings")

    return _never_worse(content, "\n".join(out))


def _group_search_lines(output: str, max_matches: int = 60) -> tuple[str, int]:
    """Group `file:line:text` matches by file path (adapted from rtk search.rs)."""
    grouped: dict[str, list[tuple[str, str]]] = {}
    unparsed: list[str] = []
    match_count = 0

    for raw in output.splitlines():
        line = raw.rstrip()
        if not line:
            continue
        m = _SEARCH_LINE_RE.match(line)
        if m:
            file_path, line_no, text = m.group(1), m.group(2), m.group(3)
            match_count += 1
            if match_count <= max_matches:
                grouped.setdefault(file_path, []).append((line_no, text.strip()))
        else:
            unparsed.append(line)

    if not grouped:
        return output, 0

    out: list[str] = []
    for file_path, entries in grouped.items():
        out.append(file_path)
        for line_no, text in entries:
            out.append(f"  {line_no}: {_truncate_chars(text, 180)}")

    if match_count > max_matches:
        out.append(f"... (+{match_count - max_matches} more matches omitted; max_matches={max_matches})")
    if unparsed:
        out.extend(unparsed[:5])

    return "\n".join(out), match_count


def _collapse_whitespace(output: str) -> str:
    """Collapse runs of 3+ blank lines and strip trailing spaces."""
    lines = [ln.rstrip() for ln in output.splitlines()]
    out: list[str] = []
    blank_run = 0
    for ln in lines:
        if ln == "":
            blank_run += 1
            if blank_run <= 2:
                out.append(ln)
        else:
            blank_run = 0
            out.append(ln)
    return "\n".join(out)


_INSTALL_NOISE_RE = re.compile(
    r"^(?:Requirement already satisfied:|Using cached |Downloading |Collecting |Preparing metadata|Getting requirements|Installing build dependencies|Building wheel|added \d+ packages|up to date in )",
    re.I,
)
_MSBUILD_WARN_RE = re.compile(r"\bwarning\s+(CS\d+|MSB\d+|NU\d+)\b", re.I)
_MSBUILD_ERR_RE = re.compile(r"\berror\s+(CS\d+|MSB\d+|NU\d+)\b|\bBuild FAILED\b|\bBuild succeeded\b", re.I)
_UNITY_CMD_RE = re.compile(r"(?:\bUnity(?:\.exe)?\b|\bunity-editor\b|-batchmode\b)", re.I)
_UNITY_SIG_RE = re.compile(r"(?:AssetDatabase|UnityShaderCompiler|DisplayProgressbar|RefreshInfo:)")
_UNITY_CS_ERR_RE = re.compile(r"\berror\s+CS\d+\b", re.I)
_UNITY_EXC_RE = re.compile(
    r"(?:\b[A-Za-z_]*Exception:|NullReferenceException|AssertionException|\bUnhandled exception\b)"
)
_UNITY_OUTCOME_RE = re.compile(
    r"(?:\b(?:PASS|FAIL|FAILED|PASSED)\b|TAMAM:|\bHATA\b|SONUÇ|Build succeeded|Build failed|Build completed)",
    re.I,
)
_MAX_UNITY_LINES = 40


def _is_unity_command(command: str, output: str = "") -> bool:
    """Detect Unity batchmode/editor commands or Unity log signatures."""
    if command and _UNITY_CMD_RE.search(command):
        return True
    if output and _UNITY_SIG_RE.search(output):
        return True
    return False


def _compress_unity_output(output: str) -> str:
    """Compress verbose Unity batchmode/Editor logs while keeping errors, exceptions, and outcomes."""
    lines = output.splitlines()
    if not lines:
        return output

    kept: list[str] = []
    seen: set[str] = set()
    err_count = 0
    exc_count = 0
    outcome_count = 0

    for line in lines:
        s = line.strip()
        if not s:
            continue
        is_err = bool(_UNITY_CS_ERR_RE.search(s))
        is_exc = bool(_UNITY_EXC_RE.search(s))
        is_outcome = bool(_UNITY_OUTCOME_RE.search(s))
        if not (is_err or is_exc or is_outcome):
            continue
        if is_err:
            err_count += 1
        if is_exc:
            exc_count += 1
        if is_outcome:
            outcome_count += 1
        norm = _normalize_log_line(s)
        if norm in seen:
            continue
        seen.add(norm)
        kept.append(_truncate_chars(s, 220))

    header = (
        f"[unity log summary: {len(lines)} lines | "
        f"errors={err_count}, exceptions={exc_count}, outcomes={outcome_count}]"
    )
    if not kept:
        summary_lines = [header, "(no CS errors, exceptions, or outcomes detected; use hub_raw for full log)"]
        return _never_worse(output, "\n".join(summary_lines))

    max_body = _MAX_UNITY_LINES - 2
    result = [header, *kept[:max_body]]
    if len(kept) > max_body:
        result.append(f"... (+{len(kept) - max_body} more key lines; use hub_raw)")
    return _never_worse(output, "\n".join(result))


def _filter_install_output(output: str) -> str:
    """Collapse repetitive pip/uv/npm/pnpm/dotnet restore noise while keeping errors and summary."""
    lines = output.splitlines()
    if len(lines) < 12:
        return _collapse_whitespace(output)
    kept: list[str] = []
    skipped = 0
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if _INSTALL_NOISE_RE.search(s):
            skipped += 1
            continue
        kept.append(_truncate_chars(line, 220))
    if skipped > 0:
        kept.insert(0, f"[install filter: collapsed {skipped} verbose progress/satisfied lines]")
    return _never_worse(output, "\n".join(kept))


def _filter_msbuild_output(output: str) -> str:
    """Deduplicate repeated MSBuild/dotnet CSxxxx warnings by code+count; keep all unique errors."""
    lines = output.splitlines()
    if len(lines) < 15:
        return _collapse_whitespace(output)
    warn_counts: dict[str, int] = {}
    warn_sample: dict[str, str] = {}
    kept: list[str] = []
    seen_errors: set[str] = set()
    for line in lines:
        s = line.strip()
        if not s:
            continue
        m_err = _MSBUILD_ERR_RE.search(s)
        if m_err:
            norm = _normalize_log_line(s)
            if norm not in seen_errors:
                seen_errors.add(norm)
                kept.append(_truncate_chars(line, 220))
            continue
        m_warn = _MSBUILD_WARN_RE.search(s)
        if m_warn:
            code = m_warn.group(1).upper()
            warn_counts[code] = warn_counts.get(code, 0) + 1
            warn_sample.setdefault(code, _truncate_chars(s, 180))
            continue
        if re.search(r"\b(?:\d+\s+Warning\(s\)|\d+\s+Error\(s\)|Time Elapsed)\b", s, re.I):
            kept.append(_truncate_chars(line, 220))
    if warn_counts:
        summary = ["[msbuild warnings summary]"]
        for code, count in sorted(warn_counts.items(), key=lambda kv: (-kv[1], kv[0])):
            summary.append(f"  {code} x{count}: {warn_sample[code]}")
        kept = summary + kept
    return _never_worse(output, "\n".join(kept))


def _infer_json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        return f"list[{len(value)}]"
    if isinstance(value, dict):
        return f"object({len(value)})"
    return type(value).__name__


def _infer_json_schema(node: Any, max_keys: int = 12) -> Any:
    if isinstance(node, dict):
        schema: dict[str, str] = {}
        items = list(node.items())
        for k, v in items[:max_keys]:
            key_str = str(k)
            if isinstance(v, list) and v and all(isinstance(el, dict) for el in v[:5]):
                elem_schema = _infer_json_schema(v, max_keys=8)
                schema[key_str] = f"list[{len(v)}]->{json.dumps(elem_schema, ensure_ascii=False, separators=(',', ':'))}"
            else:
                schema[key_str] = _infer_json_type(v)
        if len(items) > max_keys:
            schema["..."] = f"+{len(items) - max_keys} keys"
        return schema

    if isinstance(node, list):
        if not node:
            return "empty"
        sample = node[:10]
        if all(isinstance(el, dict) for el in sample):
            key_types: dict[str, list[str]] = {}
            for el in sample:
                for k, v in el.items():
                    ks = str(k)
                    t = _infer_json_type(v)
                    bucket = key_types.setdefault(ks, [])
                    if t not in bucket:
                        bucket.append(t)
            out: dict[str, str] = {}
            keys_list = list(key_types.items())
            for ks, types in keys_list[:max_keys]:
                out[ks] = "|".join(types)
            if len(keys_list) > max_keys:
                out["..."] = f"+{len(keys_list) - max_keys} keys"
            return out
        elem_types: list[str] = []
        for el in sample:
            t = _infer_json_type(el)
            if t not in elem_types:
                elem_types.append(t)
        return "|".join(elem_types)

    return _infer_json_type(node)


def _compact_json_sample(value: Any, max_str: int = 80, max_items: int = 3, depth: int = 0) -> Any:
    if depth >= 3:
        if isinstance(value, dict):
            return f"{{...({len(value)} keys)}}"
        if isinstance(value, list):
            return f"[...({len(value)} items)]"
    if isinstance(value, str):
        return value if len(value) <= max_str else value[: max_str - 3] + "..."
    if isinstance(value, list):
        head = [_compact_json_sample(el, max_str=max_str, max_items=max_items, depth=depth + 1) for el in value[:max_items]]
        if len(value) > max_items:
            head.append(f"... (+{len(value) - max_items} more items)")
        return head
    if isinstance(value, dict):
        items = list(value.items())
        compacted = {
            str(k): _compact_json_sample(v, max_str=max_str, max_items=max_items, depth=depth + 1)
            for k, v in items[:10]
        }
        if len(items) > 10:
            compacted["..."] = f"+{len(items) - 10} keys"
        return compacted
    return value


def _filter_json_dump(output: str) -> str:
    """Emit a structural summary (counts, key->type schema, 3 samples, hub_raw hint) for large JSON."""
    if len(output) <= 2500 and len(output.splitlines()) <= 40:
        return output
    stripped = output.strip()
    if not ((stripped.startswith("{") and stripped.endswith("}")) or (stripped.startswith("[") and stripped.endswith("]"))):
        return output
    try:
        parsed = json.loads(stripped)
    except Exception:
        return output

    lines: list[str] = []
    if isinstance(parsed, list):
        schema = _infer_json_schema(parsed)
        lines.append(f"[JSON_SUMMARY: root=array | items={len(parsed)}]")
        lines.append(f"schema: {json.dumps(schema, ensure_ascii=False, separators=(',', ':'))}")
        lines.append("samples (first 3):")
        for idx, entry in enumerate(parsed[:3]):
            lines.append(
                f"  [{idx}]: {json.dumps(_compact_json_sample(entry), ensure_ascii=False, separators=(',', ':'))}"
            )
        if len(parsed) > 3:
            lines.append(f"  ... (+{len(parsed) - 3} more items; use hub_raw)")
    elif isinstance(parsed, dict):
        schema = _infer_json_schema(parsed)
        list_fields = [(k, v) for k, v in parsed.items() if isinstance(v, list)]
        total_items = sum(len(v) for _, v in list_fields)
        count_part = f"keys={len(parsed)}"
        if list_fields:
            count_part += f" | total_items={total_items}"
        lines.append(f"[JSON_SUMMARY: root=object | {count_part}]")
        lines.append(f"schema: {json.dumps(schema, ensure_ascii=False, separators=(',', ':'))}")

        primary_list = max(list_fields, key=lambda kv: len(kv[1]), default=None)
        if primary_list is not None and len(primary_list[1]) > 0:
            list_key, list_val = primary_list
            lines.append(f"samples ({list_key}, first 3):")
            for idx, entry in enumerate(list_val[:3]):
                lines.append(
                    f"  {list_key}[{idx}]: {json.dumps(_compact_json_sample(entry), ensure_ascii=False, separators=(',', ':'))}"
                )
            if len(list_val) > 3:
                lines.append(f"  ... (+{len(list_val) - 3} more items; use hub_raw)")
        else:
            lines.append("samples (first 3 keys):")
            for k, v in list(parsed.items())[:3]:
                lines.append(
                    f"  {k}: {json.dumps(_compact_json_sample(v), ensure_ascii=False, separators=(',', ':'))}"
                )
            if len(parsed) > 3:
                lines.append(f"  ... (+{len(parsed) - 3} more keys; use hub_raw)")
    else:
        return output

    lines.append("hint: full JSON saved in raw_store when truncated; inspect via hub_raw(ref_id=..., query=...).")
    rendered = "\n".join(lines)
    return _never_worse(output, rendered)


def compress_output(command: str, output: str) -> str:
    """Strip ANSI codes and compress command output using rtk-derived filters."""
    cleaned = strip_ansi(output)
    if not cleaned:
        return cleaned

    cmd = " ".join(command.lower().split())

    if cmd.startswith("git diff") or " git diff" in cmd:
        return _compact_git_diff(cleaned)
    if cmd.startswith("git status") or " git status" in cmd:
        return _compact_git_status(cleaned)
    if cmd.startswith("git log") or " git log" in cmd:
        return _compact_git_log(cleaned)

    if "pytest" in cmd or "py.test" in cmd:
        return _filter_pytest_output(cleaned)
    if any(
        tok in cmd
        for tok in ("unittest", "cargo test", "go test", "npm test", "vitest", "jest", "dotnet test")
    ):
        return _filter_generic_test_output(cleaned)

    if any(
        tok in cmd
        for tok in ("pip install", "uv sync", "uv pip", "npm install", "pnpm install", "yarn install", "dotnet restore")
    ):
        return _filter_install_output(cleaned)

    if "dotnet build" in cmd or "msbuild" in cmd:
        return _filter_msbuild_output(cleaned)

    if cmd.startswith(("rg ", "grep ", "findstr ")):
        grouped, count = _group_search_lines(cleaned)
        return _never_worse(cleaned, grouped) if count > 0 else _collapse_whitespace(cleaned)

    if any(
        tok in cmd
        for tok in (
            "cargo build",
            "cargo check",
            "npm run build",
            "pnpm build",
            "yarn build",
            "tsc",
            "make ",
            "gradle",
            "mvn ",
            "go build",
        )
    ):
        return _analyze_logs(cleaned)

    if _is_unity_command(command, cleaned):
        return _compress_unity_output(cleaned)

    json_compacted = _filter_json_dump(cleaned)
    if json_compacted != cleaned:
        return json_compacted

    # Generic fallback: if output is large and log-like, summarize; otherwise collapse blank lines.
    if len(cleaned.splitlines()) >= 40:
        lower = cleaned.lower()
        if any(k in lower for k in ("error", "warning", "fatal", "panic")):
            return _analyze_logs(cleaned)

    return _collapse_whitespace(cleaned)


def _apply_line_budget(
    text: str,
    max_chars: int,
    prefix: str,
    existing_ref_id: str | None = None,
    session_id: str | None = None,
    project_root: str | Path | None = None,
) -> tuple[str, str | None]:
    """Truncate `text` on line boundaries to fit `max_chars` and persist full text via save_raw."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text, existing_ref_id

    from agent_hub.raw_store import save_raw

    ref_id = existing_ref_id or save_raw(
        text,
        prefix=prefix,
        session_id=session_id,
        project_root=project_root,
    )
    lines = text.splitlines()
    total_lines = len(lines)

    # Reserve space for the worst-case truncation footer.
    probe_notice = format_truncation_notice(
        ref_id=ref_id,
        shown=total_lines,
        total=total_lines,
        next_start=total_lines,
        next_end=total_lines,
    )
    budget = max_chars - len(probe_notice) - 1
    if budget <= 0:
        return probe_notice[:max_chars], ref_id

    kept: list[str] = []
    used = 0
    for line in lines:
        add_len = len(line) + (1 if kept else 0)
        if used + add_len > budget:
            break
        kept.append(line)
        used += add_len

    if not kept and lines:
        kept.append(lines[0][: max(budget - 3, 0)] + ("..." if budget >= 3 else ""))

    shown = len(kept)
    notice = format_truncation_notice(
        ref_id=ref_id,
        shown=shown,
        total=total_lines,
    )
    combined = "\n".join(kept) + "\n" + notice
    return combined, ref_id


def _can_wrap_with_rtk(command: str) -> list[str] | None:
    """Split a simple single command for direct `rtk <argv>` execution, or return None."""
    if not command.strip() or _SHELL_META_RE.search(command):
        return None
    try:
        argv = shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        return None
    if not argv:
        return None
    # Strip surrounding quotes left by non-POSIX shlex on Windows.
    if os.name == "nt":
        argv = [a[1:-1] if len(a) >= 2 and a[0] == a[-1] and a[0] in ("'", '"') else a for a in argv]
    # Avoid double-wrapping commands that already invoke rtk.
    if Path(argv[0]).stem.lower() == "rtk":
        return None
    return argv


def _decode_bytes(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _resolve_timeout_sec(timeout_sec: int) -> int:
    effective = timeout_sec
    if timeout_sec == _DEFAULT_EXEC_TIMEOUT_SEC:
        env_raw = os.environ.get("AGENT_HUB_EXEC_TIMEOUT_SEC", "").strip()
        if env_raw:
            try:
                effective = int(env_raw)
            except ValueError:
                effective = _DEFAULT_EXEC_TIMEOUT_SEC
    try:
        value = int(effective)
    except (TypeError, ValueError):
        value = _DEFAULT_EXEC_TIMEOUT_SEC
    return max(_MIN_EXEC_TIMEOUT_SEC, min(_MAX_EXEC_TIMEOUT_SEC, value))


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                shell=False,
                timeout=10,
            )
            return
        except Exception:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _cap_raw_for_store(text: str) -> str:
    if len(text) <= _MAX_RAW_SAVE_CHARS:
        return text
    return text[:_MAX_RAW_SAVE_CHARS] + "\n[RAW TRUNCATED AT 2 MB]"


@functools.lru_cache(maxsize=1)
def _get_rtk_bin() -> str | None:
    """Resolve `rtk` binary path once per process; call `.cache_clear()` in tests."""
    return shutil.which("rtk")


def run_exec(
    command: str,
    cwd: str | Path | None = None,
    bypass_filter: bool = False,
    project_root: str | Path | None = None,
    timeout_sec: int = 120,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Execute a shell command with rtk/built-in compression, binary guard, timeout, and raw spill."""
    config = load_project_config(project_root or cwd)
    run_cwd = str(Path(cwd).resolve()) if cwd else None
    kill_switch = os.environ.get("PARTISPANYA_DISABLED", "").strip() == "1"
    effective_timeout = _resolve_timeout_sec(timeout_sec)

    use_rtk = not bypass_filter and not kill_switch
    rtk_bin = _get_rtk_bin() if use_rtk else None
    rtk_argv = _can_wrap_with_rtk(command) if rtk_bin else None
    used_rtk = False

    if rtk_bin and rtk_argv:
        popen_args: list[str] | str = [rtk_bin, *rtk_argv]
        use_shell = False
        used_rtk = True
    else:
        popen_args = command
        use_shell = True

    started = time.monotonic()
    timed_out = False
    proc = subprocess.Popen(
        popen_args,
        cwd=run_cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=use_shell,
    )
    try:
        stdout_bytes, stderr_bytes = proc.communicate(timeout=effective_timeout)
        returncode = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_tree(proc)
        try:
            stdout_bytes, stderr_bytes = proc.communicate(timeout=5)
        except Exception:
            stdout_bytes, stderr_bytes = b"", b""
        returncode = -1
    duration_ms = int((time.monotonic() - started) * 1000)

    stdout_bytes = stdout_bytes or b""
    stderr_bytes = stderr_bytes or b""

    if timed_out:
        partial_out = _decode_bytes(stdout_bytes)
        partial_err = _decode_bytes(stderr_bytes)
        partial_raw = partial_out
        if partial_err:
            partial_raw = f"{partial_out}\n{partial_err}" if partial_out else partial_err
        redacted_partial = redact_secrets(partial_raw)
        raw_ref: str | None = None
        if redacted_partial:
            from agent_hub.raw_store import save_raw

            raw_ref = save_raw(
                _cap_raw_for_store(redacted_partial),
                prefix="exec",
                session_id=session_id,
                project_root=config.root,
            )
        header = (
            f"[EXIT_CODE: -1 | status: timeout | timeout_sec: {effective_timeout} "
            f"| duration_ms: {duration_ms}"
            f"{' | raw_ref: ' + raw_ref if raw_ref else ''}]"
        )
        body = ""
        if redacted_partial:
            body, raw_ref = _apply_line_budget(
                redacted_partial,
                max_chars=config.limits.exec_max_chars,
                prefix="exec",
                existing_ref_id=raw_ref,
                session_id=session_id,
                project_root=config.root,
            )
        parts = [header]
        if body:
            parts.append(body)
        if raw_ref and f"§ref:{raw_ref}§" not in "\n".join(parts):
            parts.append(f"§ref:{raw_ref}§")
        msg = "\n".join(parts)
        return {
            "text": msg,
            "exit_code": -1,
            "raw_chars": len(stdout_bytes) + len(stderr_bytes),
            "returned_chars": len(msg),
            "ref_id": raw_ref,
            "output_sha256": _sha256_text(redacted_partial) if redacted_partial else None,
            "used_rtk": used_rtk,
            "tier": config.tier,
            "status": "timeout",
            "duration_ms": duration_ms,
            "timed_out": True,
        }

    if is_binary_output(stdout_bytes):
        status = "ok" if returncode == 0 else "failed"
        msg = (
            f"[BINARY OUTPUT BLOCKED: stdout contains binary data "
            f"({len(stdout_bytes)} bytes). Redirect to a file or inspect with a binary tool.]"
        )
        if returncode != 0:
            msg = f"[EXIT_CODE: {returncode} | status: failed | duration_ms: {duration_ms}]\n{msg}"
        return {
            "text": msg,
            "exit_code": returncode,
            "raw_chars": len(stdout_bytes) + len(stderr_bytes),
            "returned_chars": len(msg),
            "ref_id": None,
            "used_rtk": used_rtk,
            "tier": config.tier,
            "status": status,
            "duration_ms": duration_ms,
            "timed_out": False,
        }

    raw_stdout = _decode_bytes(stdout_bytes)
    raw_stderr = _decode_bytes(stderr_bytes)
    combined_raw = raw_stdout
    if raw_stderr:
        combined_raw = f"{raw_stdout}\n{raw_stderr}" if raw_stdout else raw_stderr
    raw_chars = len(combined_raw)
    status = "ok" if returncode == 0 else "failed"

    if kill_switch:
        return {
            "text": combined_raw,
            "exit_code": returncode,
            "raw_chars": raw_chars,
            "returned_chars": len(combined_raw),
            "ref_id": None,
            "output_sha256": _sha256_text(combined_raw),
            "used_rtk": False,
            "tier": config.tier,
            "status": status,
            "duration_ms": duration_ms,
            "timed_out": False,
        }

    redacted_raw = redact_secrets(combined_raw)
    output_sha256 = _sha256_text(redacted_raw)

    if bypass_filter:
        final_text = redacted_raw
        if returncode != 0:
            header = f"[EXIT_CODE: {returncode} | status: failed | duration_ms: {duration_ms}]"
            final_text = f"{header}\n{final_text}" if final_text else header
        elif not final_text.strip():
            final_text = "[EXIT_CODE: 0 | status: ok | (no output)]"
        return {
            "text": final_text,
            "exit_code": returncode,
            "raw_chars": raw_chars,
            "returned_chars": len(final_text),
            "ref_id": None,
            "output_sha256": output_sha256,
            "used_rtk": False,
            "tier": config.tier,
            "status": status,
            "duration_ms": duration_ms,
            "timed_out": False,
        }

    if used_rtk:
        processed = strip_ansi(redacted_raw)
    else:
        processed = compress_output(command, redacted_raw)

    will_truncate = config.limits.exec_max_chars > 0 and len(processed) > config.limits.exec_max_chars
    need_raw_save = (
        len(processed) < len(redacted_raw)
        or will_truncate
        or (returncode != 0 and raw_chars > 0)
    )

    raw_ref = None
    if need_raw_save:
        from agent_hub.raw_store import save_raw

        raw_ref = save_raw(
            _cap_raw_for_store(redacted_raw),
            prefix="exec",
            session_id=session_id,
            project_root=config.root,
        )

    final_text, raw_ref = _apply_line_budget(
        processed,
        max_chars=config.limits.exec_max_chars,
        prefix="exec",
        existing_ref_id=raw_ref,
        session_id=session_id,
        project_root=config.root,
    )

    if returncode != 0:
        header = (
            f"[EXIT_CODE: {returncode} | status: failed | duration_ms: {duration_ms}"
            f"{' | raw_ref: ' + raw_ref if raw_ref else ''}]"
        )
        final_text = f"{header}\n{final_text}" if final_text else header
    elif not redacted_raw.strip():
        final_text = "[EXIT_CODE: 0 | status: ok | (no output)]"

    if raw_ref and f"§ref:{raw_ref}§" not in final_text:
        final_text = f"{final_text}\n§ref:{raw_ref}§"

    return {
        "text": final_text,
        "exit_code": returncode,
        "raw_chars": raw_chars,
        "returned_chars": len(final_text),
        "ref_id": raw_ref,
        "output_sha256": output_sha256,
        "used_rtk": used_rtk,
        "tier": config.tier,
        "status": status,
        "duration_ms": duration_ms,
        "timed_out": False,
    }


def _display_rel_path(file_path: Path, base: Path) -> str:
    try:
        return file_path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return file_path.as_posix()


def _python_search(
    pattern: str,
    target: Path,
    base_dir: Path,
    max_matches: int,
) -> tuple[list[str], int]:
    """Stdlib regex search fallback skipping IGNORED_DIRS and binary files."""
    try:
        regex = re.compile(pattern)
    except re.error:
        regex = re.compile(re.escape(pattern))

    raw_lines: list[str] = []
    match_count = 0

    if target.is_file():
        files_to_scan = [target]
    elif target.is_dir():
        files_to_scan = []
        for dirpath, dirnames, filenames in os.walk(target):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
            for name in sorted(filenames):
                fp = Path(dirpath) / name
                if is_binary_file(fp):
                    continue
                files_to_scan.append(fp)
    else:
        return [], 0

    for fp in files_to_scan:
        if is_binary_file(fp):
            continue
        try:
            with fp.open("rb") as fh:
                head = fh.read(_BINARY_SAMPLE_BYTES)
                if b"\x00" in head:
                    continue
                rest = fh.read()
            content = (head + rest).decode("utf-8", errors="replace")
        except OSError:
            continue

        rel = _display_rel_path(fp, base_dir)
        for idx, line in enumerate(content.splitlines(), start=1):
            if regex.search(line):
                match_count += 1
                raw_lines.append(f"{rel}:{idx}:{line}")
                # Collect a small headroom beyond max_matches for accurate counts without unbounded memory.
                if match_count >= max_matches * 5 and match_count >= 500:
                    return raw_lines, match_count

    return raw_lines, match_count


def run_search(
    pattern: str,
    path: str = ".",
    max_matches: int = 60,
    project_root: str | Path | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Search files using ripgrep when available or Python stdlib fallback, grouped by file."""
    base_root = Path(project_root).expanduser().resolve() if project_root else Path.cwd().resolve()
    config = load_project_config(base_root)

    target = Path(path)
    if not target.is_absolute():
        target = (base_root / target).resolve()
    else:
        target = target.resolve()

    rg_bin = shutil.which("rg")
    raw_lines: list[str] = []
    used_rg = False

    if rg_bin and target.exists():
        cmd = [
            rg_bin,
            "--no-heading",
            "--line-number",
            "--color",
            "never",
        ]
        for ignored in sorted(IGNORED_DIRS):
            cmd.extend(["-g", f"!{ignored}/"])
        cmd.extend(["--", pattern, str(target)])
        proc = subprocess.run(cmd, cwd=str(base_root), capture_output=True, shell=False)
        if proc.returncode in (0, 1):
            used_rg = True
            text = strip_ansi(_decode_bytes(proc.stdout or b""))
            for ln in text.splitlines():
                m = _SEARCH_LINE_RE.match(ln)
                if m:
                    rel = _display_rel_path(Path(m.group(1)), base_root)
                    raw_lines.append(f"{rel}:{m.group(2)}:{m.group(3)}")

    if not used_rg:
        raw_lines, _ = _python_search(pattern, target, base_root, max_matches=max_matches)

    raw_text = "\n".join(raw_lines)
    raw_chars = len(raw_text)

    if not raw_lines:
        empty_msg = f"No matches for pattern: {pattern}"
        return {
            "text": empty_msg,
            "raw_chars": 0,
            "returned_chars": len(empty_msg),
            "match_count": 0,
            "ref_id": None,
            "tier": config.tier,
        }

    grouped_text, match_count = _group_search_lines(raw_text, max_matches=max_matches)
    final_text, ref_id = _apply_line_budget(
        grouped_text,
        max_chars=config.limits.search_max_chars,
        prefix="search",
        session_id=session_id,
        project_root=config.root,
    )

    return {
        "text": final_text,
        "raw_chars": raw_chars,
        "returned_chars": len(final_text),
        "match_count": match_count,
        "ref_id": ref_id,
        "tier": config.tier,
    }


__all__ = [
    "strip_ansi",
    "redact_secrets",
    "is_binary_output",
    "compress_output",
    "run_exec",
    "run_search",
]
