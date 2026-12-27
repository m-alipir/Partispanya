"""Antigravity PreToolUse token-guard hook adapter (Python stdlib only, <20ms).

Strictly follows the protojson camelCase schema defined in agy-customizations/docs/hooks.md:
- Reads toolCall.name and toolCall.args (CommandLine, Path, StartLine, EndLine) from stdin.
- Logs every call to AGENT_HUB_HOME/logs/hooks.jsonl (default ~/.agent-hub/logs/hooks.jsonl).
- Emits ONLY valid PreToolUseHookResult keys (decision, reason, overwrite) to stdout.
- For large read_file calls (>16KB) without StartLine/EndLine, returns an `overwrite`
  bounding StartLine=1 and EndLine=<read_cap> instead of denying.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

READ_MAX_BYTES = 16 * 1024
DEFAULT_READ_CAP = 120
MAX_LOG_LEN = 240

BINARY_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".heif", ".bmp", ".ico",
    ".pdf", ".docx", ".doc", ".pptx", ".ppt", ".odt", ".odp",
    ".xlsx", ".xls", ".ods",
    ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac",
    ".mp4", ".webm", ".mkv", ".mov", ".zip", ".bin",
})

PLUGIN_CACHE_RE = re.compile(r"(?:^|[\s\"'\\/])\.codex[\\/]plugins[\\/]cache(?=$|[\s\"'\\/])", re.I)
READ_CMD_RE = re.compile(r"^(?:get-content|gc|type|cat)(?=\s|$)", re.I)
MULTI_PATH_COMMA_RE = re.compile(r"^(?:get-content|gc)\s+(?:(?:-path|-literalpath)\s+)?[^\s|\-]+,", re.I)
SLEEP_CMD_RE = re.compile(r"^(?:start-sleep|sleep)(?=\s|$)", re.I)
TIMEOUT_T_RE = re.compile(r"^timeout(?:\.exe)?\s+/t(?=\s|$)", re.I)
RG_CMD_RE = re.compile(r"^rg(?:\.exe)?(?=\s|$)", re.I)
RG_BOUNDED_FLAG_RE = re.compile(r"(?:^|\s)(?:-m\s*\d+|--max-count(?:=|\s+)\d+|--version|--help)(?=\s|$)", re.I)
SELECT_FIRST_RE = re.compile(r"\bselect(?:-object)?\b[^|;\r\n]*\s-first\s+\d+\b", re.I)
LINE_LIMIT_INLINE_RE = re.compile(r"(?:^|\s)(?:-totalcount|-tail|-head)(?:\s+|=)\d+\b", re.I)
LINE_LIMIT_PIPE_RE = re.compile(r"^(?:select(?:-object)?\b[^|]*\s-(?:first|last)\s+\d+|head(?:\s|$)|tail(?:\s|$))", re.I)
DOWNLOAD_CMD_RE = re.compile(r"^(?:curl(?:\.exe)?|invoke-webrequest|iwr)(?=\s|$)", re.I)
DOWNLOAD_OUTFILE_RE = re.compile(r"(?:^|\s)(?:-o\b|--output\b|-outfile\b|-O\b|--remote-name\b|-I\b|--head\b)", re.I)
MEDIA_EXT_RE = re.compile(
    r"\.(?:ts|mp4|m4s|m4a|mkv|mov|webm|ogg|opus|mp3|wav|flac|aac|png|jpe?g|webp|gif|avif|bmp|ico|pdf|zip|bin)(?:[?#][^\s\"']*)?(?=$|[\s\"'])",
    re.I,
)
TOKEN_RE = re.compile(r'"[^"]*"|\'[^\']*\'|\S+')
VALUE_FLAGS = frozenset({
    "-totalcount", "-tail", "-head", "-readcount", "-encoding",
    "-delimiter", "-filter", "-include", "-exclude",
})
DEFAULT_ORCHESTRATOR_PATTERNS = ("carbon", "neon", "gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-terra")
DEFAULT_WORKER_PATTERNS = ("helium", "hydrogen", "flash", "gpt-6-luna")
HEAVY_TEST_CMD_RE = re.compile(
    r"\b(?:pytest|py\.test|python(?:3)?(?:\.exe)?\s+-m\s+pytest|npm(?:\.cmd|\.exe)?\s+(?:run\s+)?test|pnpm(?:\.cmd|\.exe)?\s+(?:run\s+)?test|yarn(?:\.cmd|\.exe)?\s+test|npx(?:\.cmd|\.exe)?\s+(?:vitest|jest|playwright)|cargo(?:\.exe)?\s+test|go(?:\.exe)?\s+test|dotnet(?:\.exe)?\s+test|mvn(?:\.cmd|\.bat)?\s+test|gradle(?:\.bat)?\s+test)\b",
    re.I,
)
DIRECT_EDIT_CMD_RE = re.compile(
    r"^(?:set-content|add-content|out-file|clear-content|new-item|remove-item|move-item|copy-item|tee|touch|apply_patch)(?=\s|$)|\bsed\s+-i\b|\bperl\s+-i\b|\bgit\s+(?:commit|push|reset|checkout|merge|rebase|cherry-pick|stash)\b",
    re.I,
)
REDIRECT_WRITE_RE = re.compile(r"(?:^|[^>&12])>{1,2}\s*(?!&|/dev/null\b|\$null\b)\S+", re.I)
EDIT_TOOL_NAMES = frozenset({
    "write_file",
    "edit_file",
    "apply_patch",
    "replace_file_content",
    "multi_replace_file_content",
    "create_file",
})


def _get_read_cap() -> int:
    raw = os.environ.get("TOKEN_GUARD_READ_CAP", "")
    try:
        val = int(raw)
        if val > 0:
            return val
    except ValueError:
        pass
    return DEFAULT_READ_CAP


def _get_log_path() -> Path:
    hub_home = os.environ.get("AGENT_HUB_HOME") or str(Path.home() / ".agent-hub")
    return Path(hub_home) / "logs" / "hooks.jsonl"


def _append_log(entry: dict) -> None:
    try:
        log_path = _get_log_path()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _strip_quoted(text: str) -> str:
    out = []
    quote = None
    for i, ch in enumerate(text):
        prev = text[i - 1] if i > 0 else ""
        if quote:
            if ch == quote and prev not in ("`", "\\"):
                out.append(quote)
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            continue
        out.append(ch)
    return "".join(out)


def _split_quotes_aware(text: str, seps: tuple[str, ...]) -> list[str]:
    parts = []
    buf = []
    quote = None
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        prev = text[i - 1] if i > 0 else ""
        if quote:
            buf.append(ch)
            if ch == quote and prev not in ("`", "\\"):
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        matched = None
        for sep in seps:
            if text.startswith(sep, i):
                matched = sep
                break
        if matched:
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
            i += len(matched)
            continue
        buf.append(ch)
        i += 1
    seg = "".join(buf).strip()
    if seg:
        parts.append(seg)
    return parts


def _normalize_stage(stage: str) -> str:
    return re.sub(r"^(?:&|\.|do|then|else)\s+", "", stage.strip(), flags=re.I).strip()


def _extract_read_target(raw_stage: str) -> str | None:
    tokens = TOKEN_RE.findall(raw_stage)
    if len(tokens) < 2:
        return None
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low in ("-path", "-literalpath"):
            if i + 1 < len(tokens):
                return tokens[i + 1].strip("\"'")
            return None
        if tok.startswith("-"):
            if low in VALUE_FLAGS:
                i += 2
            else:
                i += 1
            continue
        return tok.strip("\"'")
    return None


def _is_large_file(target: str | None, cwd: str) -> bool:
    if not target or "*" in target or "?" in target:
        return False
    try:
        p = Path(target)
        resolved = p if p.is_absolute() else (Path(cwd) / p)
        st = resolved.stat()
        return resolved.is_file() and st.st_size > READ_MAX_BYTES
    except OSError:
        return False


def _detect_active_model(payload: dict) -> str:
    if isinstance(payload, dict):
        for key in ("model", "modelName", "model_name"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return (os.environ.get("AGENT_HUB_ACTIVE_MODEL") or os.environ.get("CODEX_MODEL") or "").strip()


def _is_orchestrator_model(model: str) -> bool:
    if not model:
        return False
    low = model.strip().lower()
    if any(pat in low for pat in DEFAULT_WORKER_PATTERNS):
        return False
    return any(pat in low for pat in DEFAULT_ORCHESTRATOR_PATTERNS)


def _normalize_segment_for_lock(raw_seg: str) -> str:
    norm = _normalize_stage(raw_seg)
    if not norm:
        return ""
    if norm[0] in ("'", '"'):
        quote = norm[0]
        close_idx = -1
        for i in range(1, len(norm)):
            if norm[i] == quote and norm[i - 1] not in ("`", "\\"):
                close_idx = i
                break
        if close_idx > 0:
            inner = norm[1:close_idx]
            rest = norm[close_idx + 1 :]
            parts = [p for p in re.split(r"[\\/]", inner) if p]
            base = parts[-1] if parts else inner
            return f"{base}{_strip_quoted(rest)}"
    return _strip_quoted(norm)


def _evaluate_orchestrator_lock(tool_name: str, command: str, model: str) -> tuple[str, str | None, str | None]:
    if not _is_orchestrator_model(model):
        return ("allow", None, None)

    if tool_name.lower() in EDIT_TOOL_NAMES:
        return (
            "deny",
            "orchestrator-lock",
            f"Blocked by orchestrator-lock: active model '{model}' cannot call direct edit tool '{tool_name}'. Delegate to worker (fork_context: false).",
        )

    if command.strip():
        raw_segments = _split_quotes_aware(
            command,
            ("&&", "||", ";", "|", "\r", "\n", "(", ")", "{", "}"),
        )
        segments = [_normalize_segment_for_lock(s) for s in raw_segments if s.strip()]
        stripped = _strip_quoted(command)
        if any(HEAVY_TEST_CMD_RE.search(seg) or DIRECT_EDIT_CMD_RE.search(seg) for seg in segments) or REDIRECT_WRITE_RE.search(stripped):
            return (
                "deny",
                "orchestrator-lock",
                f"Blocked by orchestrator-lock: active model '{model}' cannot run heavy test/edit shell commands directly. Delegate to worker (fork_context: false).",
            )

    return ("allow", None, None)


def _evaluate_command(command: str, cwd: str, model: str = "") -> tuple[str, str | None, str | None]:
    """Returns (decision, rule, reason)."""
    if not command.strip():
        return ("allow", None, None)

    lock_decision, lock_rule, lock_reason = _evaluate_orchestrator_lock("run_command", command, model)
    if lock_decision == "deny":
        return (lock_decision, lock_rule, lock_reason)

    if PLUGIN_CACHE_RE.search(command):
        return (
            "deny",
            "codex-plugin-cache",
            "Blocked access to .codex\\plugins\\cache. Do not read cached plugin bundles directly.",
        )

    stripped = _strip_quoted(command)
    segments = [
        _normalize_stage(s)
        for s in re.split(r"(?:&&|\|\||[;|\r\n(){}])+", stripped)
        if s.strip()
    ]

    for seg in segments:
        if SLEEP_CMD_RE.search(seg) or TIMEOUT_T_RE.search(seg):
            return (
                "deny",
                "sleep-polling",
                "Blocked Start-Sleep/sleep/timeout /t polling wait. Use reactive notifications instead.",
            )

    read_count = 0
    for seg in segments:
        if READ_CMD_RE.search(seg):
            read_count += 1
            if MULTI_PATH_COMMA_RE.search(seg):
                return (
                    "deny",
                    "multi-file-read",
                    "Blocked multi-file Get-Content/gc command. Read a single bounded range or use rg.",
                )
    if read_count >= 2:
        return (
            "deny",
            "chained-file-read",
            f"Blocked chained file read commands ({read_count}x). Use rg or a single bounded read.",
        )

    statements = _split_quotes_aware(command, ("&&", "||", ";", "\r\n", "\n", "\r", "{", "}"))
    for stmt in statements:
        stages = [_normalize_stage(s) for s in _split_quotes_aware(stmt, ("|",))]
        for idx, stage in enumerate(stages):
            stage_stripped = _strip_quoted(stage)
            downstream = [_strip_quoted(s) for s in stages[idx + 1 :]]

            if READ_CMD_RE.search(stage_stripped):
                has_inline = bool(LINE_LIMIT_INLINE_RE.search(stage_stripped))
                has_pipe = any(LINE_LIMIT_PIPE_RE.search(d) for d in downstream)
                if not has_inline and not has_pipe:
                    target = _extract_read_target(stage)
                    if _is_large_file(target, cwd):
                        return (
                            "deny",
                            "unbounded-file-read",
                            f"Blocked unbounded read of large file (>16KB): {target}. Add -TotalCount/-Tail or Select-Object -First.",
                        )

            if RG_CMD_RE.search(stage_stripped):
                has_bound = bool(RG_BOUNDED_FLAG_RE.search(stage_stripped))
                has_select_first = any(SELECT_FIRST_RE.search(d) for d in downstream)
                if not has_bound and not has_select_first:
                    return (
                        "deny",
                        "unbounded-rg",
                        "Blocked unbounded rg command. Add -m/--max-count or pipe to Select-Object -First.",
                    )

            if DOWNLOAD_CMD_RE.search(stage_stripped):
                has_out = bool(DOWNLOAD_OUTFILE_RE.search(stage_stripped))
                if not has_out and MEDIA_EXT_RE.search(stage):
                    return (
                        "deny",
                        "media-to-stdout",
                        "Blocked downloading binary/media file directly to stdout. Specify -o / -OutFile.",
                    )

    return ("allow", None, None)


def _evaluate_read_file(args: dict, cwd: str) -> dict:
    """Returns a valid protojson PreToolUse result dict for read_file."""
    raw_path = args.get("Path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return {"decision": "allow"}

    start_line = args.get("StartLine")
    end_line = args.get("EndLine")
    if start_line is not None and end_line is not None:
        return {"decision": "allow"}

    p = Path(raw_path)
    resolved = p if p.is_absolute() else (Path(cwd) / p)
    if resolved.suffix.lower() in BINARY_EXTS:
        return {"decision": "allow"}

    try:
        st = resolved.stat()
        if not resolved.is_file() or st.st_size <= READ_MAX_BYTES:
            return {"decision": "allow"}
    except OSError:
        return {"decision": "allow"}

    cap = _get_read_cap()
    if start_line is None and end_line is None:
        return {
            "decision": "allow",
            "reason": f"Auto-bounded large read_file (>16KB) to lines 1-{cap}.",
            "overwrite": {
                "StartLine": 1,
                "EndLine": cap,
            },
        }
    if start_line is not None and end_line is None:
        try:
            start_int = max(1, int(start_line))
        except (TypeError, ValueError):
            start_int = 1
        return {
            "decision": "allow",
            "reason": f"Auto-bounded large read_file (>16KB) to lines {start_int}-{start_int + cap - 1}.",
            "overwrite": {
                "EndLine": start_int + cap - 1,
            },
        }
    return {"decision": "allow"}


ARCH_HEAD_LINES = 18
MAX_STATE_LINES = 44


def _get_hub_home() -> Path:
    raw = os.environ.get("AGENT_HUB_HOME")
    return Path(raw) if raw else (Path.home() / ".agent-hub")


def _resolve_cwd(payload: dict) -> str:
    if isinstance(payload, dict):
        cwd = payload.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            return cwd.strip()
        ws = payload.get("workspacePaths")
        if isinstance(ws, list):
            for item in ws:
                if isinstance(item, str) and item.strip():
                    return item.strip()
    return os.getcwd()


def _find_project_root(start_dir: str) -> Path | None:
    try:
        current = Path(start_dir).resolve()
    except OSError:
        current = Path(start_dir)
    skip_roots: set[Path] = set()
    try:
        skip_roots.add(Path.home().resolve())
    except OSError:
        pass
    raw_hub_home = os.environ.get("AGENT_HUB_HOME")
    if raw_hub_home:
        try:
            skip_roots.add(Path(raw_hub_home).resolve().parent)
        except OSError:
            pass
    for _ in range(20):
        if current not in skip_roots and (current / ".agent-hub" / "manifest.json").is_file():
            return current
        parent = current.parent
        if parent == current:
            break
        current = parent
    return None


def _read_text_safe(file_path: Path, max_lines: int = 0) -> str:
    try:
        if not file_path.is_file():
            return ""
        text = file_path.read_text(encoding="utf-8").strip()
        if max_lines > 0 and text:
            return "\n".join(text.splitlines()[:max_lines])
        return text
    except OSError:
        return ""


def _read_json_safe(file_path: Path) -> dict:
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _run_git(cwd: Path, args: list[str]) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _read_latest_telemetry_status(project_root: Path) -> dict:
    hub_home = _get_hub_home()
    candidates = [
        project_root / ".agent-hub" / "telemetry.jsonl",
        hub_home / "telemetry.jsonl",
        hub_home / "logs" / "telemetry.jsonl",
    ]
    test_re = re.compile(r"\b(?:pytest|test|cargo|npm|vitest|jest)\b", re.I)
    for candidate in candidates:
        try:
            if not candidate.is_file():
                continue
            size = candidate.stat().st_size
            read_size = min(size, 8192)
            with candidate.open("rb") as fh:
                if size > read_size:
                    fh.seek(size - read_size)
                chunk = fh.read(read_size).decode("utf-8", errors="ignore")
            lines = [ln for ln in chunk.splitlines() if ln.strip()]
            for line in reversed(lines):
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                kind = str(rec.get("type") or rec.get("event") or rec.get("tool") or "").lower()
                cmd = str(rec.get("cmd") or rec.get("command") or "")
                if "test" in kind or "exec" in kind or test_re.search(cmd):
                    exit_code = rec.get("exit_code")
                    if not isinstance(exit_code, int):
                        exit_code = rec.get("exitCode") if isinstance(rec.get("exitCode"), int) else None
                    status = rec.get("status")
                    if not status:
                        status = "passed" if exit_code == 0 else (f"failed({exit_code})" if exit_code is not None else "unknown")
                    return {
                        "status": str(status),
                        "exit_code": exit_code,
                        "cmd": cmd[:120],
                        "ts": rec.get("ts"),
                    }
        except OSError:
            continue
    return {"status": "unknown", "exit_code": None, "cmd": "", "ts": None}


def _build_auto_continue_directive(state: dict) -> str:
    cp = state.get("auto_checkpoint") if isinstance(state.get("auto_checkpoint"), dict) else {}
    git_status_short = cp.get("git_status_short")
    git_status_list = cp.get("git_status")
    dirty = (
        bool(cp.get("is_dirty"))
        or bool(cp.get("dirty"))
        or (isinstance(git_status_short, str) and bool(git_status_short.strip()))
        or (isinstance(git_status_list, list) and len(git_status_list) > 0)
    )
    last_test = cp.get("last_test") if isinstance(cp.get("last_test"), dict) else {}
    raw_test_status = cp.get("last_test_status") or last_test.get("status") or ""
    test_status = str(raw_test_status).lower()
    failed_test = (
        "fail" in test_status
        or (isinstance(last_test.get("exit_code"), int) and last_test.get("exit_code") != 0)
    )

    if dirty or failed_test:
        reasons = []
        if dirty:
            reasons.append("dirty git working tree")
        if failed_test:
            reasons.append(f"failed last test ({raw_test_status or 'non-zero exit'})")
        return f"Smart Auto-Continue: Detected {' and '.join(reasons)}. Inspect and fix those first before starting new tasks."

    active_raw = state.get("active_task")
    active = active_raw if isinstance(active_raw, str) else (json.dumps(active_raw, ensure_ascii=False) if active_raw else "")
    next_q = state.get("next_queue")
    first_queue = ""
    if isinstance(next_q, list) and next_q:
        item = next_q[0]
        first_queue = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
    target = active or first_queue
    if target:
        return f"Smart Auto-Continue: Working tree is clean. Start immediately on `{target}` without asking for confirmation."
    return "Smart Auto-Continue: Working tree is clean and no queued task is recorded."


def _render_state_md(state: dict) -> str:
    cp = state.get("auto_checkpoint") if isinstance(state.get("auto_checkpoint"), dict) else {}
    locked_raw = state.get("locked_decisions")
    locked = locked_raw[:6] if isinstance(locked_raw, list) else []
    locked_lines = [f"- {d}" for d in locked] if locked else ["- (none)"]

    status_raw = cp.get("git_status_short")
    if isinstance(status_raw, str) and status_raw.strip():
        status_lines = [f"- `{ln}`" for ln in status_raw.strip().splitlines()[:6]]
    else:
        status_lines = ["- clean"]

    diff_raw = cp.get("git_diff_stat")
    if isinstance(diff_raw, str) and diff_raw.strip():
        diff_lines = [f"- {ln}" for ln in diff_raw.strip().splitlines()[:4]]
    else:
        diff_lines = ["- no unstaged diff"]

    queue_raw = state.get("next_queue")
    queue = queue_raw[:5] if isinstance(queue_raw, list) else []
    if queue:
        queue_lines = [
            f"{idx + 1}. {item if isinstance(item, str) else (item.get('title') if isinstance(item, dict) and item.get('title') else json.dumps(item, ensure_ascii=False))}"
            for idx, item in enumerate(queue)
        ]
    else:
        queue_lines = ["- (empty)"]

    at = state.get("active_task")
    if isinstance(at, str):
        active_task = at
    elif isinstance(at, dict):
        prefix = f"[{at['id']}] " if at.get("id") else ""
        title = at.get("title") or "(none)"
        retry = at.get("retry_count", 0)
        status = at.get("status") or "idle"
        active_task = f"{prefix}{title} (retry={retry}, status={status})"
    else:
        active_task = "(none)"

    ts = cp.get("ts") or datetime.now(timezone.utc).isoformat()
    branch = cp.get("git_branch") or "unknown"
    dirty_str = "yes" if cp.get("is_dirty") else "no"
    test_status = cp.get("last_test_status") or "UNKNOWN"
    test_summary = f" ({cp['last_test_summary']})" if cp.get("last_test_summary") else ""

    lines = [
        "# STATE (auto-generated)",
        f"- Updated: {ts} | Branch: {branch} | Dirty: {dirty_str}",
        f"- Last Test/Exec: {test_status}{test_summary}",
        "## Locked Decisions",
        *locked_lines,
        "## Active Task",
        f"- {active_task}",
        "## Next Queue",
        *queue_lines,
        "## Auto Checkpoint",
        *status_lines,
        *diff_lines,
    ]
    return "\n".join(lines[:MAX_STATE_LINES]) + "\n"


def _missing_manifest_fields(manifest: dict | None) -> list[str]:
    if not isinstance(manifest, dict):
        return ["schema_version", "preset", "session_start_mode", "role_policies.researcher"]
    missing: list[str] = []
    sv = manifest.get("schema_version")
    if not isinstance(sv, (int, float)) or isinstance(sv, bool) or sv < 2:
        missing.append("schema_version")
    if not manifest.get("preset"):
        missing.append("preset")
    if not manifest.get("session_start_mode"):
        missing.append("session_start_mode")
    role_policies = manifest.get("role_policies")
    if not isinstance(role_policies, dict) or not role_policies.get("researcher"):
        missing.append("role_policies.researcher")
    return missing


_VALID_SESSION_START_MODES = frozenset({"passive_brief", "auto_continue"})


def _resolve_session_start_mode(manifest: dict) -> str:
    if isinstance(manifest, dict):
        candidates = [manifest.get("session_start_mode")]
        policy = manifest.get("policy")
        if isinstance(policy, dict):
            candidates.append(policy.get("session_start_mode"))
        role_policies = manifest.get("role_policies")
        if isinstance(role_policies, dict):
            candidates.append(role_policies.get("session_start_mode"))
        for candidate in candidates:
            mode = str(candidate or "").strip().lower()
            if mode in _VALID_SESSION_START_MODES:
                return mode
    return "passive_brief"


def _handle_session_start(payload: dict, cwd: str) -> dict:
    t0 = time.perf_counter()
    ts = datetime.now(timezone.utc).isoformat()
    project_root = _find_project_root(cwd)
    if project_root is None:
        _append_log({
            "ts": ts,
            "agent": "antigravity",
            "hook": "SessionStart",
            "decision": "allow",
            "project_root": None,
            "session_start_mode": "none",
            "has_state_md": False,
            "has_arch_md": False,
            "context_chars": 0,
            "duration_ms": round((time.perf_counter() - t0) * 1000, 2),
        })
        return {}

    hub_dir = project_root / ".agent-hub"
    state_md = _read_text_safe(hub_dir / "STATE.md")
    arch_head = _read_text_safe(hub_dir / "arch.md", ARCH_HEAD_LINES)
    state_json = _read_json_safe(hub_dir / "state.json")
    manifest_json = _read_json_safe(hub_dir / "manifest.json")
    missing_fields = _missing_manifest_fields(manifest_json)
    session_start_mode = _resolve_session_start_mode(manifest_json)
    if session_start_mode == "auto_continue":
        directive = _build_auto_continue_directive(state_json)
    else:
        directive = (
            "Passive Brief: Follow the user's current prompt first. "
            "Only resume tasks from .agent-hub/STATE.md if the user asks."
        )

    sections = []
    if state_md:
        sections.append(state_md)
    if arch_head:
        sections.append(f"## Arch Summary\n{arch_head}")
    if missing_fields:
        sections.append(
            "Upgrade Notice: This repo uses an older .agent-hub/manifest.json schema "
            f"(missing: {', '.join(missing_fields)}). Mention to the user in one sentence "
            "that they can safely run `hub upgrade` (non-destructive) when convenient."
        )
    sections.append(f"## Directive\n{directive}")
    additional_context = "\n\n".join(sections)

    _append_log({
        "ts": ts,
        "agent": "antigravity",
        "hook": "SessionStart",
        "decision": "allow",
        "project_root": str(project_root),
        "session_start_mode": session_start_mode,
        "has_state_md": bool(state_md),
        "has_arch_md": bool(arch_head),
        "context_chars": len(additional_context),
        "duration_ms": round((time.perf_counter() - t0) * 1000, 2),
    })

    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": additional_context,
                }
            }
        ]
    }


def _handle_stop(payload: dict, cwd: str) -> dict:
    now_iso = datetime.now(timezone.utc).isoformat()
    project_root = _find_project_root(cwd)
    if project_root is None:
        _append_log({
            "ts": now_iso,
            "agent": "antigravity",
            "hook": "Stop",
            "decision": "allow",
            "dirty": False,
            "last_test_status": "unknown",
            "state_md": False,
        })
        return {"decision": "allow"}

    hub_dir = project_root / ".agent-hub"
    state_json_path = hub_dir / "state.json"
    state_md_path = hub_dir / "STATE.md"

    git_branch = _run_git(project_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    status_raw = _run_git(project_root, ["status", "--short"])
    diff_stat_raw = _run_git(project_root, ["diff", "--stat"])
    git_status = [ln for ln in status_raw.splitlines() if ln.strip()]
    git_diff_stat = [ln for ln in diff_stat_raw.splitlines() if ln.strip()]
    last_test = _read_latest_telemetry_status(project_root)
    raw_status = str(last_test.get("status") or "")
    if raw_status == "passed":
        normalized_test_status = "PASS"
    elif raw_status.startswith("failed"):
        normalized_test_status = "FAIL"
    else:
        normalized_test_status = "UNKNOWN"

    state = _read_json_safe(state_json_path)
    existing_cp = state.get("auto_checkpoint") if isinstance(state.get("auto_checkpoint"), dict) else {}
    last_outcome_sig = str(existing_cp.get("last_outcome_sig") or "")

    try:
        at = state.get("active_task") if isinstance(state.get("active_task"), dict) else None
        title = str(at.get("title") or "").strip() if at else ""
        status = str(at.get("status") or "").lower() if at else ""
        retries = max(0, int(at.get("retry_count") or 0)) if at else 0
        is_completed_pass = status in ("done", "completed") and normalized_test_status == "PASS"
        is_escalated = retries >= 2
        if title and (is_completed_pass or is_escalated):
            sig = f"{at.get('id') or ''}|{title}|{status}|{retries}|{normalized_test_status}"
            if sig != last_outcome_sig:
                outcome_path = _get_hub_home() / "logs" / "outcomes.jsonl"
                outcome_path.parent.mkdir(parents=True, exist_ok=True)
                rec = {
                    "ts": now_iso,
                    "prompt": title,
                    "predicted_category": "",
                    "chosen_role": "expert" if is_escalated else "worker",
                    "retry_count": retries,
                    "file_count": len(at.get("target_files")) if isinstance(at.get("target_files"), list) else 0,
                    "tier": "medium",
                    "test_status": normalized_test_status,
                    "resolved_category": "architectural" if is_escalated else None,
                    "resolved_delegate": True if is_escalated else None,
                    "explicit": False,
                    "source": "antigravity-stop",
                }
                with outcome_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                last_outcome_sig = sig
    except Exception:
        pass

    state["auto_checkpoint"] = {
        "ts": now_iso,
        "git_branch": git_branch,
        "git_status_short": "\n".join(git_status[:20]),
        "git_diff_stat": "\n".join(git_diff_stat[:12]),
        "is_dirty": len(git_status) > 0,
        "last_test_status": normalized_test_status,
        "last_test_summary": last_test.get("cmd") or "",
        "session_warning": existing_cp.get("session_warning") or "",
        "last_outcome_sig": last_outcome_sig,
        "source": "antigravity-stop",
    }

    try:
        hub_dir.mkdir(parents=True, exist_ok=True)
        state_json_path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        state_md_path.write_text(_render_state_md(state), encoding="utf-8")
    except OSError:
        pass

    _append_log({
        "ts": now_iso,
        "agent": "antigravity",
        "hook": "Stop",
        "decision": "allow",
        "dirty": len(git_status) > 0,
        "last_test_status": raw_status or "unknown",
        "state_md": state_md_path.is_file(),
    })

    return {"decision": "allow"}


def main() -> None:
    cli_args = sys.argv[1:]
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    cwd = _resolve_cwd(payload)
    hook_event = str(payload.get("hookEventName") or "")

    if "--session-start" in cli_args or hook_event == "SessionStart":
        sys.stdout.write(json.dumps(_handle_session_start(payload, cwd)))
        return

    if "--stop" in cli_args or hook_event == "Stop":
        sys.stdout.write(json.dumps(_handle_stop(payload, cwd)))
        return

    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        sys.stdout.write(json.dumps({"decision": "allow"}))
        return

    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    active_model = _detect_active_model(payload)
    ts = datetime.now(timezone.utc).isoformat()

    result: dict = {"decision": "allow"}
    rule: str | None = None
    target_summary = ""

    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or "")
        target_summary = cmd[:MAX_LOG_LEN]
        decision, rule, reason = _evaluate_command(cmd, cwd, model=active_model)
        result = {"decision": decision}
        if reason:
            result["reason"] = reason
    elif tool_name == "read_file":
        target_summary = str(args.get("Path") or "")[:MAX_LOG_LEN]
        result = _evaluate_read_file(args, cwd)
        if "overwrite" in result:
            rule = "read-file-overwrite-cap"
    elif tool_name.lower() in EDIT_TOOL_NAMES:
        target_summary = str(args.get("Path") or "")[:MAX_LOG_LEN]
        decision, rule, reason = _evaluate_orchestrator_lock(tool_name, "", active_model)
        result = {"decision": decision}
        if reason:
            result["reason"] = reason

    _append_log({
        "ts": ts,
        "agent": "antigravity",
        "tool": tool_name,
        "decision": "overwrite" if "overwrite" in result else result["decision"],
        "rule": rule,
        "reason": result.get("reason"),
        "target": target_summary,
    })

    sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
    main()
