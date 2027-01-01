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

ORCHESTRATOR_IMAGE_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".heif", ".bmp", ".ico",
})
ORCHESTRATOR_MD_EXTS = frozenset({".md", ".markdown"})
ORCHESTRATOR_DENIED_READ_EXTS = frozenset({
    ".pdf", ".txt", ".log", ".jsonl", ".ndjson",
    ".csv", ".tsv", ".xml", ".sql", ".har", ".dump", ".out",
})
ORCHESTRATOR_STRUCTURED_DATA_EXTS = frozenset({".json", ".yaml", ".yml"})
ORCHESTRATOR_MD_MAX_BYTES = 48 * 1024  # ~12k tokens
ORCHESTRATOR_MD_MAX_LINES = 1000
ORCHESTRATOR_STRUCTURED_MAX_BYTES = 24 * 1024  # ~6k tokens
ORCHESTRATOR_MD_SAMPLE_BYTES = 12 * 1024
ORCHESTRATOR_MD_LOG_NAME_RE = re.compile(
    r"(?:^|[._-])(?:log|logs|transcript|dump|stdout|stderr)\.(?:md|markdown)$",
    re.I,
)
ORCHESTRATOR_MD_LOG_LINE_RE = re.compile(
    r"^(?:\s*\[?\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"
    r"|\s*\d{2}:\d{2}:\d{2}[.,]\d{3}"
    r"|\s*(?:\[(?:INFO|WARN|WARNING|ERROR|DEBUG|TRACE|FATAL|CRITICAL)\]|(?:INFO|WARN|WARNING|ERROR|DEBUG|TRACE|FATAL|CRITICAL)\s*[:|\-\]])"
    r"|\s*\{[^\r\n]*\"(?:ts|timestamp|level|msg|message|event|logger|tool|decision)\"\s*:"
    r"|\s*(?:Traceback \(most recent call last\):|File \".*\", line \d+|at\s+\S+\s+\([^)]+:\d+:\d+\)|FAILED\s+\S+::))",
    re.I,
)
ORCHESTRATOR_CORE_MD_RE = re.compile(
    r"(?:^|[\\/])(?:\.agent-hub[\\/](?:STATE|arch|lessons)\.md|HANDOFF\.md)$",
    re.I,
)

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
TRANSCRIPT_TAIL_BYTES = 64 * 1024
QUOTA_THRESHOLDS = {
    "small": 45000,
    "medium": 60000,
    "large": 80000,
}
DEFAULT_SOFT_QUOTA_TOKENS = 60000
DEFAULT_HARD_QUOTA_TOKENS = 100000
LONG_CONTEXT_MIN_HARD_TOKENS = 350000
COMPACTION_NUDGE = (
    "Task boundary / context budget: update .agent-hub/STATE.md & docs, "
    "then run /compact or start a new chat before the next task."
)
MODEL_TOKEN_TIERS = {
    "local": {
        "keywords": ("llama", "ollama", "local", "opencoder"),
        "warn": 250000,
        "critical": None,
        "hard_block": False,
    },
    "worker": {
        "keywords": ("luna", "hydrogen", "flash", "haiku", "mini", "qwen3.8-flash"),
        "warn": 250000,
        "critical": None,
        "hard_block": False,
    },
    "heavy": {
        "keywords": ("astra", "carbon", "neon", "opus", "qwen4-max", "qwen-max", "pro"),
        "warn": 65000,
        "critical": 120000,
        "hard_block": True,
    },
    "medium": {
        "keywords": ("sol", "helium", "sonnet", "qwen-coder", "qwen-plus"),
        "warn": 120000,
        "critical": 220000,
        "hard_block": True,
    },
}
CATCH22_MCP_TOOLS = frozenset({"hub_raw", "hub_project"})
READ_ONLY_TOOL_NAMES = frozenset({"read_file", "view_file", "view_file_outline", "view_code_item"})
STATE_MD_PATH_RE = re.compile(
    r"(?:^|[\s\"'`=/\\])(?:\.agent-hub[\\/]STATE\.md|(?:\.agent-hub[\\/])?HANDOFF\.md)(?=$|[\s\"'`)|;&])",
    re.I,
)
RECOVERY_CMD_RE = re.compile(
    r"^(?:hub(?:\.exe)?\s+(?:handoff|state|doctor|pause)|git(?:\.exe)?\s+(?:status|diff))(?=\s|$)",
    re.I,
)
HEAVY_TEST_CMD_RE = re.compile(
    r"\b(?:pytest|py\.test|python(?:3)?(?:\.exe)?\s+-m\s+pytest|npm(?:\.cmd|\.exe)?\s+(?:run\s+)?test|pnpm(?:\.cmd|\.exe)?\s+(?:run\s+)?test|yarn(?:\.cmd|\.exe)?\s+test|npx(?:\.cmd|\.exe)?\s+(?:vitest|jest|playwright)|cargo(?:\.exe)?\s+test|go(?:\.exe)?\s+test|dotnet(?:\.exe)?\s+test|mvn(?:\.cmd|\.bat)?\s+test|gradle(?:\.bat)?\s+test)\b",
    re.I,
)
NOISY_TEST_NUDGE_RE = re.compile(
    r"\b(?:cargo(?:\.exe)?\s+test|pytest|py\.test|python(?:3)?(?:\.exe)?\s+-m\s+(?:pytest|unittest)|unittest|npm(?:\.cmd|\.exe)?\s+(?:run\s+)?test)\b",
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


SUBAGENT_REUSE_LIMIT = 2
SUBAGENT_STATE_TTL_S = 2 * 60 * 60
SUBAGENT_STATE_MAX_KEYS = 20
SUBAGENT_STATE_MAX_RECIPIENTS = 50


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


def _parse_positive_int(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        n = int(value)
        return n if n > 0 else None
    if isinstance(value, str) and value.strip():
        try:
            n = int(float(value.strip()))
            return n if n > 0 else None
        except ValueError:
            return None
    return None


def _get_antigravity_brain_dir() -> Path:
    override = os.environ.get("ANTIGRAVITY_BRAIN_DIR", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".gemini" / "antigravity" / "brain"


def _read_antigravity_transcript_meta(payload: dict) -> dict:
    """Fast ~64KB tail reader for Antigravity transcript.jsonl.

    Returns {"model": str, "context_tokens": int | None, "transcript_path": str | None}.
    """
    conv_id = ""
    if isinstance(payload, dict):
        for key in ("conversationId", "conversation_id"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                conv_id = val.strip()
                break
    if not conv_id:
        conv_id = (os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()
    if not conv_id:
        return {"model": "", "context_tokens": None, "transcript_path": None}

    transcript_path = (
        _get_antigravity_brain_dir()
        / conv_id
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    try:
        st = transcript_path.stat()
        if not transcript_path.is_file() or st.st_size <= 0:
            return {"model": "", "context_tokens": None, "transcript_path": str(transcript_path)}
        read_size = min(st.st_size, TRANSCRIPT_TAIL_BYTES)
        with transcript_path.open("rb") as fh:
            if st.st_size > read_size:
                fh.seek(st.st_size - read_size)
            chunk = fh.read(read_size)
    except OSError:
        return {"model": "", "context_tokens": None, "transcript_path": str(transcript_path)}

    lines = chunk.decode("utf-8", errors="replace").splitlines()
    if st.st_size > read_size and lines:
        lines = lines[1:]

    latest_model = ""
    latest_context_tokens: int | None = None
    for raw_line in reversed(lines):
        if not raw_line.strip():
            continue
        try:
            rec = json.loads(raw_line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if not latest_model:
            rec_model = rec.get("model") or rec.get("model_name")
            if isinstance(rec_model, str) and rec_model.strip():
                latest_model = rec_model.strip()
        if latest_context_tokens is None:
            has_in = "input_tokens" in rec
            has_cache = "cache_read_tokens" in rec
            if has_in or has_cache:
                in_tok = int(rec.get("input_tokens") or 0) if isinstance(rec.get("input_tokens"), (int, float)) else 0
                cache_tok = int(rec.get("cache_read_tokens") or 0) if isinstance(rec.get("cache_read_tokens"), (int, float)) else 0
                total = in_tok + cache_tok
                if total >= 0:
                    latest_context_tokens = total
        if latest_model and latest_context_tokens is not None:
            break

    return {
        "model": latest_model,
        "context_tokens": latest_context_tokens,
        "transcript_path": str(transcript_path),
    }


def _detect_active_model(payload: dict, transcript_meta: dict | None = None) -> str:
    if isinstance(payload, dict):
        for key in ("model", "modelName", "model_name"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    env_model = (os.environ.get("AGENT_HUB_ACTIVE_MODEL") or os.environ.get("CODEX_MODEL") or "").strip()
    if env_model:
        return env_model
    if isinstance(transcript_meta, dict):
        tr_model = str(transcript_meta.get("model") or "").strip()
        if tr_model:
            return tr_model
    return ""


def _classify_model_tier(model: str | None) -> str:
    low = str(model or "").strip().lower()
    if not low:
        return ""
    for tier_key in ("local", "worker", "heavy", "medium"):
        spec = MODEL_TOKEN_TIERS[tier_key]
        if any(re.search(r"(?<![a-z])" + re.escape(kw) + r"(?![a-z])", low) for kw in spec["keywords"]):
            return tier_key
    return ""


def _resolve_quota_limits(manifest: dict | None, active_model: str = "") -> tuple[int, int | None]:
    manifest_data = manifest if isinstance(manifest, dict) else {}
    quota_cfg = manifest_data.get("quota") if isinstance(manifest_data.get("quota"), dict) else {}
    tier_raw = str(manifest_data.get("tier") or "medium").strip().lower()
    tier_soft = QUOTA_THRESHOLDS.get(tier_raw, DEFAULT_SOFT_QUOTA_TOKENS)

    model_tier = _classify_model_tier(active_model)
    if model_tier in MODEL_TOKEN_TIERS:
        spec = MODEL_TOKEN_TIERS[model_tier]
        soft = int(spec["warn"])
        hard: int | None = int(spec["critical"]) if spec["critical"] is not None else None
        hard_block = bool(spec["hard_block"])
    else:
        soft = tier_soft
        hard = DEFAULT_HARD_QUOTA_TOKENS
        hard_block = True

    explicit_manifest_soft = (
        _parse_positive_int(quota_cfg.get("soft_tokens"))
        or _parse_positive_int(manifest_data.get("soft_quota_tokens"))
        or _parse_positive_int(manifest_data.get("quota_soft_limit"))
    )
    session_threshold = _parse_positive_int(manifest_data.get("session_token_threshold"))
    if explicit_manifest_soft:
        soft = explicit_manifest_soft
    elif session_threshold and (not model_tier or session_threshold != tier_soft):
        soft = session_threshold

    manifest_hard = (
        _parse_positive_int(manifest_data.get("quota_hard_limit"))
        or _parse_positive_int(quota_cfg.get("hard_tokens"))
        or _parse_positive_int(manifest_data.get("hard_quota_tokens"))
    )
    if hard_block and manifest_hard:
        hard = manifest_hard

    preset = str(manifest_data.get("preset") or "").strip().lower()
    if preset == "long_context":
        if hard_block and hard is not None:
            hard = manifest_hard if manifest_hard else max(hard, LONG_CONTEXT_MIN_HARD_TOKENS)
    elif preset == "economy":
        if not explicit_manifest_soft:
            soft = max(1, int(round(soft * 0.75)))
        if hard_block and hard is not None and not manifest_hard:
            hard = max(1, int(round(hard * 0.75)))

    env_soft = _parse_positive_int(os.environ.get("AGENT_HUB_SOFT_QUOTA_TOKENS"))
    if env_soft:
        soft = env_soft
    env_hard = _parse_positive_int(os.environ.get("AGENT_HUB_HARD_QUOTA_TOKENS"))
    if env_hard:
        hard = env_hard

    return (soft, hard)


def _is_state_md_handoff(tool_name: str, target_path: str = "", command: str = "") -> bool:
    if tool_name.lower() in EDIT_TOOL_NAMES and target_path:
        norm = target_path.replace("/", "\\").lower()
        if (
            norm.endswith("\\.agent-hub\\state.md")
            or norm == ".agent-hub\\state.md"
            or norm.endswith("\\handoff.md")
            or norm == "handoff.md"
        ):
            return True
    if command:
        if RECOVERY_CMD_RE.match(command.strip()):
            return True
        if STATE_MD_PATH_RE.search(command):
            return True
    return False


def _is_catch22_recovery_allowed(
    tool_name: str, args: dict | None = None, target_path: str = "", command: str = ""
) -> bool:
    norm = str(tool_name or "").strip().lower()
    if _is_send_message_tool(norm):
        return True
    if norm in READ_ONLY_TOOL_NAMES:
        return True
    if any(
        norm == t or norm.endswith(f"__{t}") or norm.endswith(f":{t}") or norm.endswith(f".{t}")
        for t in CATCH22_MCP_TOOLS
    ):
        return True
    if norm == "call_mcp_tool" and isinstance(args, dict):
        mcp_tool = str(args.get("ToolName") or args.get("tool_name") or "").strip().lower()
        if mcp_tool in CATCH22_MCP_TOOLS:
            return True
    return _is_state_md_handoff(tool_name, target_path=target_path, command=command)


def _extract_session_tokens(payload: dict, transcript_meta: dict | None = None) -> int | None:
    raw_payload_tokens = payload.get("session_tokens") if isinstance(payload, dict) and "session_tokens" in payload else None
    has_payload_tokens = isinstance(payload, dict) and "session_tokens" in payload
    env_tokens_raw = os.environ.get("AGENT_HUB_SESSION_TOKENS", "")

    if has_payload_tokens:
        return _parse_positive_int(raw_payload_tokens)
    if env_tokens_raw.strip():
        return _parse_positive_int(env_tokens_raw)
    if isinstance(transcript_meta, dict):
        return _parse_positive_int(transcript_meta.get("context_tokens"))
    return None


def _has_completed_task(state: dict | None) -> bool:
    if not isinstance(state, dict):
        return False
    at = state.get("active_task")
    if not isinstance(at, dict):
        return False
    return str(at.get("status") or "").strip().lower() in ("done", "completed")


_PROTECTED_SELF_MOD_RE = re.compile(
    r"(?:^|[\s\"'`=(;,\\/])(?:\.codex[\\/]+|\.claude[\\/]+|\.agent-hub[\\/]+(?:config|manifest)\b|adapters[\\/]+|AGENTS\.md(?=$|[\s\"'`);,|&]))",
    re.I,
)
_SELF_MOD_REDIRECT_RE = re.compile(
    r"(?:^|[^>&12])>{1,2}\s*(?!&|/dev/null\b|\$null\b)(?:\"([^\"]+)\"|'([^']+)'|([^\s;|&]+))",
    re.I,
)
_SELF_MOD_WRITER_CMD_RE = re.compile(
    r"^(?:out-file|set-content|add-content|clear-content|tee|tee-object)(?=\s|$)",
    re.I,
)
_INLINE_SCRIPT_CMD_RE = re.compile(
    r"^(?:python(?:3)?|node)(?:\.exe)?\s+(?:-[a-zA-Z]+\s+)*(?:-c|-e|--eval)(?=\s|$)",
    re.I,
)
_INLINE_WRITE_HINT_RE = re.compile(
    r"(?:writeFile|appendFile|createWriteStream|unlink|rmSync|rmdir|rename|copyFile|write_text|write_bytes|os\.remove|os\.replace|os\.unlink|shutil\.|truncate|open\s*\([^)]*,\s*['\"][^'\"]*[wax+])",
    re.I,
)
_INIT_TIER_IGNORE_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "dist", "build",
    "__pycache__", "Library", "Temp", "Obj", "target", ".next", ".cache", "out",
})
_MAX_WARN_STATE_ENTRIES = 64


def _normalize_path_for_match(target_path: str) -> str:
    if not isinstance(target_path, str) or not target_path.strip():
        return ""
    try:
        resolved = str(Path(target_path.strip()).resolve())
    except OSError:
        resolved = os.path.abspath(target_path.strip())
    resolved = resolved.rstrip("/\\") or resolved
    return resolved.lower() if os.name == "nt" else resolved


def _read_global_config() -> dict:
    defaults = {
        "install_mode": "global_prompt",
        "prompt_uninitialized": True,
        "default_scope": "local_only",
        "ignored_projects": [],
    }
    raw = _read_json_safe(_get_hub_home() / "global.json")
    if not isinstance(raw, dict) or not raw:
        return defaults
    install_mode = raw.get("install_mode")
    prompt_uninit = raw.get("prompt_uninitialized")
    default_scope = raw.get("default_scope")
    ignored = raw.get("ignored_projects")
    return {
        "install_mode": install_mode.strip().lower() if isinstance(install_mode, str) and install_mode.strip() else defaults["install_mode"],
        "prompt_uninitialized": prompt_uninit if isinstance(prompt_uninit, bool) else defaults["prompt_uninitialized"],
        "default_scope": default_scope.strip().lower() if isinstance(default_scope, str) and default_scope.strip() else defaults["default_scope"],
        "ignored_projects": [item for item in ignored if isinstance(item, str) and item.strip()] if isinstance(ignored, list) else defaults["ignored_projects"],
    }


def _is_ignored_project(dir_path: str, global_cfg: dict) -> bool:
    ignored = global_cfg.get("ignored_projects")
    if not isinstance(ignored, list) or not ignored:
        return False
    norm_dir = _normalize_path_for_match(dir_path)
    if not norm_dir:
        return False
    sep = "\\" if os.name == "nt" else "/"
    for entry in ignored:
        norm_entry = _normalize_path_for_match(entry)
        if not norm_entry:
            continue
        if norm_dir == norm_entry or norm_dir.startswith(norm_entry + sep):
            return True
    return False


def _is_excluded_root_dir(dir_path: str) -> bool:
    norm_target = _normalize_path_for_match(dir_path)
    if not norm_target:
        return True
    home = Path.home()
    excluded = [
        str(home),
        str(home / "Desktop"),
        str(home / "Downloads"),
        str(home / "Documents"),
        os.environ.get("TEMP", ""),
        os.environ.get("TMP", ""),
        os.environ.get("TMPDIR", ""),
    ]
    import tempfile
    excluded.append(tempfile.gettempdir())
    for ex in excluded:
        if ex and norm_target == _normalize_path_for_match(ex):
            return True
    return False


def _estimate_tier_and_preset(dir_path: str) -> tuple[str, str]:
    root = Path(dir_path)
    try:
        if (root / "Assets").is_dir():
            return ("large", "performance")
    except OSError:
        pass
    file_count = 0
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        cur, depth = stack.pop()
        try:
            entries = list(cur.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir():
                    if depth < 3 and entry.name not in _INIT_TIER_IGNORE_DIRS:
                        stack.append((entry, depth + 1))
                elif entry.is_file():
                    file_count += 1
                    if file_count > 150:
                        return ("large", "performance")
            except OSError:
                continue
    if file_count <= 30:
        return ("small", "economy")
    return ("medium", "balanced")


def _should_emit_init_nudge(cwd: str, session_id: str) -> bool:
    state_path = _get_hub_home() / "logs" / "ag-warn-state.json"
    state = _read_json_safe(state_path)
    if not isinstance(state, dict):
        state = {}
    key = f"{_normalize_path_for_match(cwd)}::{(session_id or 'default').strip() or 'default'}::smart-init-nudge"
    if isinstance(state.get(key), dict):
        return False
    state[key] = {"ts": time.time(), "once": True}
    if len(state) > _MAX_WARN_STATE_ENTRIES:
        sorted_keys = sorted(state.keys(), key=lambda k: float((state.get(k) or {}).get("ts") or 0))
        for k in sorted_keys[: len(state) - _MAX_WARN_STATE_ENTRIES]:
            state.pop(k, None)
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state) + "\n", encoding="utf-8")
    except OSError:
        pass
    return True


def _evaluate_self_modification_lock(command: str) -> tuple[str, str | None, str | None]:
    if not isinstance(command, str) or not command.strip():
        return ("allow", None, None)
    statements = _split_quotes_aware(command, ("&&", "||", ";", "\r\n", "\n", "\r"))
    for stmt in statements:
        for redir_match in _SELF_MOD_REDIRECT_RE.finditer(stmt):
            target = redir_match.group(1) or redir_match.group(2) or redir_match.group(3) or ""
            if _PROTECTED_SELF_MOD_RE.search(target):
                return (
                    "deny",
                    "self-modification-lock",
                    f"Blocked by self-modification-lock: redirection writes to protected path '{target}'.",
                )
        for stage in _split_quotes_aware(stmt, ("|",)):
            stage_trim = stage.strip()
            if _SELF_MOD_WRITER_CMD_RE.search(stage_trim) and _PROTECTED_SELF_MOD_RE.search(stage_trim):
                return (
                    "deny",
                    "self-modification-lock",
                    "Blocked by self-modification-lock: file write command targets protected config/guard path.",
                )
            if (
                _INLINE_SCRIPT_CMD_RE.search(stage_trim)
                and _PROTECTED_SELF_MOD_RE.search(stage_trim)
                and _INLINE_WRITE_HINT_RE.search(stage_trim)
            ):
                return (
                    "deny",
                    "self-modification-lock",
                    "Blocked by self-modification-lock: inline script writes to protected config/guard path.",
                )
    return ("allow", None, None)


def _evaluate_marathon_quota(
    payload: dict,
    tool_name: str,
    target_path: str,
    command: str,
    cwd: str,
    transcript_meta: dict | None = None,
    active_model: str = "",
) -> tuple[str, str | None, str | None, int | None]:
    """Returns (decision, rule, reason, context_tokens)."""
    tokens = _extract_session_tokens(payload, transcript_meta=transcript_meta)

    if tokens is None or tokens <= 0:
        return ("allow", None, None, tokens)

    project_root = _find_project_root(cwd)
    manifest = _read_json_safe(project_root / ".agent-hub" / "manifest.json") if project_root else {}
    resolved_model = active_model or _detect_active_model(payload, transcript_meta=transcript_meta)
    soft_limit, hard_limit = _resolve_quota_limits(manifest, active_model=resolved_model)

    tool_call = payload.get("toolCall") if isinstance(payload, dict) else None
    args = tool_call.get("args") if isinstance(tool_call, dict) and isinstance(tool_call.get("args"), dict) else {}

    compaction_mode = str(
        os.environ.get("AGENT_HUB_COMPACTION_MODE")
        or (manifest.get("compaction_mode") if isinstance(manifest, dict) else "")
        or "native_first"
    ).strip().lower()
    if compaction_mode == "native_first":
        profile_map = {"economy": 64_000, "balanced": 120_000, "extended": 240_000, "long_context": 240_000}
        prof_key = str(
            (manifest.get("context_profile") if isinstance(manifest, dict) else "")
            or (manifest.get("preset") if isinstance(manifest, dict) else "")
            or "balanced"
        ).strip().lower()
        custom_target = (
            manifest.get("auto_compact_token_limit")
            if isinstance(manifest, dict)
            else None
        )
        try:
            target_tokens = int(custom_target) if custom_target else profile_map.get(prof_key, 120_000)
        except (TypeError, ValueError):
            target_tokens = profile_map.get(prof_key, 120_000)
        checkpoint_threshold = int(round(target_tokens * 0.85))
        safety_hard_raw = manifest.get("safety_hard_limit") if isinstance(manifest, dict) else None
        try:
            safety_hard = int(safety_hard_raw) if safety_hard_raw else None
        except (TypeError, ValueError):
            safety_hard = None
        if safety_hard is not None and safety_hard > 0 and tokens >= safety_hard:
            if project_root is None:
                return (
                    "allow",
                    "marathon-quota-guard-warn",
                    f"WARNING [marathon-quota-guard] (portable warn-only): context size ({tokens}/{safety_hard}) in native_first compaction mode. {COMPACTION_NUDGE}",
                    tokens,
                )
            if not _is_catch22_recovery_allowed(tool_name, args=args, target_path=target_path, command=command):
                return (
                    "deny",
                    "marathon-quota-guard",
                    f"Blocked by safety hard limit ({tokens}/{safety_hard}) in native_first compaction mode. {COMPACTION_NUDGE}",
                    tokens,
                )
        if tokens >= checkpoint_threshold:
            return (
                "allow",
                "marathon-quota-guard-warn",
                f"WARNING [marathon-quota-guard]: context size ({tokens} tokens) approaching compaction target ({target_tokens}, profile '{prof_key}'). {COMPACTION_NUDGE}",
                tokens,
            )
        return ("allow", None, None, tokens)

    if hard_limit is not None and tokens >= hard_limit:
        if project_root is None:
            return (
                "allow",
                "marathon-quota-guard-warn",
                f"WARNING [marathon-quota-guard] (portable warn-only): context size ({tokens} tokens) reached limit ({hard_limit}). {COMPACTION_NUDGE}",
                tokens,
            )
        if _is_catch22_recovery_allowed(tool_name, args=args, target_path=target_path, command=command):
            return (
                "allow",
                "marathon-quota-guard-handoff",
                f"WARNING [marathon-quota-guard]: Allowing recovery/handoff tool '{tool_name}' while context is {tokens} tokens (limit {hard_limit}). {COMPACTION_NUDGE}",
                tokens,
            )
        return (
            "deny",
            "marathon-quota-guard",
            f"Blocked by marathon-quota-guard: context size ({tokens} tokens) reached hard limit ({hard_limit}). Write a 10-line handoff to .agent-hub/STATE.md and ask the user to open a new chat.",
            tokens,
        )

    if tokens >= soft_limit:
        budget_str = f"{soft_limit}/{hard_limit}" if hard_limit is not None else f"{soft_limit} (no hard block)"
        return (
            "allow",
            "marathon-quota-guard-warn",
            f"WARNING [marathon-quota-guard]: context size ({tokens} tokens) reached soft threshold ({budget_str}). {COMPACTION_NUDGE}",
            tokens,
        )

    return ("allow", None, None, tokens)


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


def _is_orchestrator_lock_enabled(manifest: dict | None) -> bool:
    if not isinstance(manifest, dict):
        return True
    role_policies = manifest.get("role_policies")
    if not isinstance(role_policies, dict):
        return True
    orch = role_policies.get("orchestrator")
    if not isinstance(orch, dict):
        return True
    if orch.get("strict_orchestrator_lock") is False:
        return False
    return True


def _evaluate_orchestrator_lock(
    tool_name: str,
    command: str,
    model: str,
    target_path: str = "",
    is_managed: bool = True,
    strict_orchestrator_lock: bool = True,
) -> tuple[str, str | None, str | None]:
    if not is_managed or not strict_orchestrator_lock or not _is_orchestrator_model(model):
        return ("allow", None, None)

    if tool_name.lower() in EDIT_TOOL_NAMES:
        if _is_state_md_handoff(tool_name, target_path=target_path):
            return ("allow", None, None)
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


def _is_log_like_markdown(resolved: Path) -> tuple[bool, str]:
    """Fast heuristic (<5ms) to block log/dump files disguised as .md."""
    if ORCHESTRATOR_MD_LOG_NAME_RE.search(resolved.name):
        return (True, f"filename '{resolved.name}' matches log/dump pattern")
    try:
        with resolved.open("rb") as fh:
            sample = fh.read(ORCHESTRATOR_MD_SAMPLE_BYTES)
    except OSError:
        return (False, "")

    text = sample.decode("utf-8", errors="replace")
    non_empty = [ln for ln in text.splitlines() if ln.strip()][:80]
    if not non_empty:
        return (False, "")

    max_len = max(len(ln) for ln in non_empty)
    if max_len > 4000:
        return (True, f"contains single oversized line ({max_len} chars, dump/minified)")

    if len(non_empty) >= 3:
        avg_len = sum(len(ln) for ln in non_empty) / len(non_empty)
        if avg_len > 600:
            return (True, f"average line length too high ({int(avg_len)} chars, dump/minified)")

    if len(non_empty) >= 8:
        log_hits = sum(1 for ln in non_empty if ORCHESTRATOR_MD_LOG_LINE_RE.match(ln))
        ratio = log_hits / len(non_empty)
        if ratio >= 0.35:
            return (
                True,
                f"content looks like a log/dump ({log_hits}/{len(non_empty)} sampled lines match log/trace/JSONL patterns)",
            )

    return (False, "")


def _evaluate_orchestrator_read_policy(
    target_path: str,
    cwd: str,
    model: str,
    *,
    is_managed: bool = True,
    strict_orchestrator_lock: bool = True,
    manifest: dict | None = None,
) -> tuple[str, str | None, str | None]:
    """Restricts orchestrator direct file reads to images and bounded, non-log Markdown."""
    if (
        not is_managed
        or not strict_orchestrator_lock
        or not _is_orchestrator_model(model)
        or not target_path
        or "*" in target_path
        or "?" in target_path
    ):
        return ("allow", None, None)

    p = Path(target_path)
    resolved = p if p.is_absolute() else (Path(cwd) / p)
    ext = resolved.suffix.lower()

    if ext in ORCHESTRATOR_IMAGE_EXTS:
        return ("allow", None, None)

    if ext in ORCHESTRATOR_DENIED_READ_EXTS:
        return (
            "deny",
            "orchestrator-read-policy",
            f"Blocked by orchestrator-read-policy: active orchestrator '{model}' cannot directly read '{ext}' file '{resolved.name}'. Delegate extraction/indexing to a Worker (Luna/Flash) and consume a concise summary.",
        )

    if ext in ORCHESTRATOR_STRUCTURED_DATA_EXTS:
        try:
            st = resolved.stat()
            if resolved.is_file() and st.st_size > ORCHESTRATOR_STRUCTURED_MAX_BYTES:
                kb = round(st.st_size / 1024, 1)
                return (
                    "deny",
                    "orchestrator-read-policy",
                    f"Blocked by orchestrator-read-policy: structured data file '{resolved.name}' ({kb}KB > {ORCHESTRATOR_STRUCTURED_MAX_BYTES // 1024}KB) is too large for orchestrator direct read. Delegate to a Worker (Luna/Flash).",
                )
        except OSError:
            pass
        return ("allow", None, None)

    if ext in ORCHESTRATOR_MD_EXTS:
        if ORCHESTRATOR_CORE_MD_RE.search(str(resolved)):
            return ("allow", None, None)

        max_md_bytes = ORCHESTRATOR_MD_MAX_BYTES
        max_md_lines = ORCHESTRATOR_MD_MAX_LINES
        if isinstance(manifest, dict):
            orch_cfg = (manifest.get("role_policies") or {}).get("orchestrator")
            if isinstance(orch_cfg, dict):
                cfg_bytes = _parse_positive_int(orch_cfg.get("max_md_bytes"))
                cfg_lines = _parse_positive_int(orch_cfg.get("max_md_lines"))
                if cfg_bytes:
                    max_md_bytes = cfg_bytes
                if cfg_lines:
                    max_md_lines = cfg_lines

        try:
            st = resolved.stat()
            if resolved.is_file():
                if st.st_size > max_md_bytes:
                    kb = round(st.st_size / 1024, 1)
                    return (
                        "deny",
                        "orchestrator-read-policy",
                        f"Blocked by orchestrator-read-policy: Markdown file '{resolved.name}' ({kb}KB > {max_md_bytes // 1024}KB limit) is too large for orchestrator direct read. Delegate indexing/summarization to a Worker (Luna/Flash).",
                    )
                is_log, log_reason = _is_log_like_markdown(resolved)
                if is_log:
                    return (
                        "deny",
                        "orchestrator-read-policy",
                        f"Blocked by orchestrator-read-policy: Markdown file '{resolved.name}' rejected ({log_reason}). Do not bypass log/dump restrictions via .md; delegate to a Worker (Luna/Flash).",
                    )
                line_count = resolved.read_bytes().count(b"\n") + 1
                if line_count > max_md_lines:
                    return (
                        "deny",
                        "orchestrator-read-policy",
                        f"Blocked by orchestrator-read-policy: Markdown file '{resolved.name}' ({line_count} lines > {max_md_lines} line limit) is too long for orchestrator direct read. Delegate to a Worker (Luna/Flash).",
                    )
        except OSError:
            pass
        return ("allow", None, None)

    return ("allow", None, None)


def _evaluate_command(
    command: str,
    cwd: str,
    model: str = "",
    is_managed: bool = True,
    strict_orchestrator_lock: bool | None = None,
    manifest: dict | None = None,
) -> tuple[str, str | None, str | None]:
    """Returns (decision, rule, reason)."""
    if not command.strip():
        return ("allow", None, None)

    self_mod_decision, self_mod_rule, self_mod_reason = _evaluate_self_modification_lock(command)
    if self_mod_decision == "deny":
        return (self_mod_decision, self_mod_rule, self_mod_reason)

    if strict_orchestrator_lock is None:
        if is_managed:
            if manifest is None:
                pr = _find_project_root(cwd)
                manifest = _read_json_safe(pr / ".agent-hub" / "manifest.json") if pr else {}
            strict_lock = _is_orchestrator_lock_enabled(manifest)
        else:
            strict_lock = True
    else:
        strict_lock = bool(strict_orchestrator_lock)

    lock_decision, lock_rule, lock_reason = _evaluate_orchestrator_lock(
        "run_command",
        command,
        model,
        is_managed=is_managed,
        strict_orchestrator_lock=strict_lock,
    )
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
                target = _extract_read_target(stage)
                if target:
                    rp_decision, rp_rule, rp_reason = _evaluate_orchestrator_read_policy(
                        target,
                        cwd,
                        model,
                        is_managed=is_managed,
                        strict_orchestrator_lock=strict_lock,
                        manifest=manifest,
                    )
                    if rp_decision == "deny":
                        return (rp_decision, rp_rule, rp_reason)
                has_inline = bool(LINE_LIMIT_INLINE_RE.search(stage_stripped))
                has_pipe = any(LINE_LIMIT_PIPE_RE.search(d) for d in downstream)
                if not has_inline and not has_pipe:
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

    if NOISY_TEST_NUDGE_RE.search(stripped) and _find_project_root(cwd) is not None:
        return (
            "allow",
            "prefer-hub-exec",
            "Tip: In Partispanya-managed repos, prefer hub_exec for noisy test/build commands (output filtering + raw_store recovery).",
        )

    return ("allow", None, None)


def _get_subagent_state_path() -> Path:
    hub_home = os.environ.get("AGENT_HUB_HOME") or str(Path.home() / ".agent-hub")
    return Path(hub_home) / "logs" / "antigravity-subagent-guard.json"


def _read_subagent_state() -> dict:
    try:
        raw = _get_subagent_state_path().read_text(encoding="utf-8")
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_subagent_state(state: dict) -> None:
    try:
        state_path = _get_subagent_state_path()
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass


def _is_send_message_tool(tool_name: str) -> bool:
    norm = str(tool_name or "").strip().lower()
    return norm == "send_message" or norm.endswith(":send_message") or norm.endswith(".send_message")


def _extract_subagent_session_id(payload: dict, cwd: str) -> str:
    if isinstance(payload, dict):
        for key in ("session_id", "sessionId", "conversationId", "conversation_id"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:120]
    env_conv = (os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()
    if env_conv:
        return env_conv[:120]
    return str(cwd or "default")[:120]


def _extract_subagent_recipient(args: dict) -> str:
    if not isinstance(args, dict):
        return "__default__"
    for key in (
        "Recipient",
        "recipient",
        "conversation_id",
        "conversationId",
        "agent_id",
        "agentId",
        "target",
        "id",
        "name",
    ):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:120]
    return "__default__"


def _evaluate_subagent_reuse(args: dict, payload: dict, cwd: str) -> tuple[str, str | None, str | None]:
    now = time.time()
    session_key = _extract_subagent_session_id(payload, cwd)
    raw_state = _read_subagent_state()

    entries = [
        (k, v)
        for k, v in raw_state.items()
        if isinstance(v, dict) and (now - float(v.get("updated_at") or 0)) <= SUBAGENT_STATE_TTL_S
    ]
    entries.sort(key=lambda item: float(item[1].get("updated_at") or 0), reverse=True)
    state = dict(entries[:SUBAGENT_STATE_MAX_KEYS])

    bucket = state.get(session_key)
    if not isinstance(bucket, dict):
        bucket = {"send_counts": {}, "updated_at": now}

    recipient = _extract_subagent_recipient(args)
    send_counts = bucket.get("send_counts")
    if not isinstance(send_counts, dict):
        send_counts = {}
    count = int(send_counts.get(recipient) or 0) + 1
    send_counts[recipient] = count

    if len(send_counts) > SUBAGENT_STATE_MAX_RECIPIENTS:
        oldest_key = next(iter(send_counts))
        del send_counts[oldest_key]

    bucket["send_counts"] = send_counts
    bucket["updated_at"] = now
    state[session_key] = bucket
    _write_subagent_state(state)

    if count > SUBAGENT_REUSE_LIMIT:
        return (
            "allow",
            "subagent-reuse-bloat",
            f"Repeated send_message reuse on subagent '{recipient}' ({count}x > {SUBAGENT_REUSE_LIMIT}). Spawn a fresh stateless worker to prevent context snowballing.",
        )
    return ("allow", None, None)


def _evaluate_read_file(
    args: dict,
    cwd: str,
    *,
    model: str = "",
    is_managed: bool = False,
    strict_orchestrator_lock: bool = True,
    manifest: dict | None = None,
) -> dict:
    """Returns a valid protojson PreToolUse result dict for read_file."""
    raw_path = args.get("Path") or args.get("TargetFile") or args.get("file_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return {"decision": "allow"}

    rp_decision, rp_rule, rp_reason = _evaluate_orchestrator_read_policy(
        raw_path,
        cwd,
        model,
        is_managed=is_managed,
        strict_orchestrator_lock=strict_orchestrator_lock,
        manifest=manifest,
    )
    if rp_decision == "deny":
        return {"decision": "deny", "reason": rp_reason, "_rule": rp_rule}

    start_line = args.get("StartLine")
    end_line = args.get("EndLine")
    if start_line is not None and end_line is not None:
        return {"decision": "allow"}

    p = Path(raw_path)
    resolved = p if p.is_absolute() else (Path(cwd) / p)
    ext = resolved.suffix.lower()
    if ext in BINARY_EXTS:
        return {"decision": "allow"}
    # Orchestrator reading a policy-approved Markdown doc (<= 48KB, non-log): allow full read without 120-line truncation.
    if (
        is_managed
        and strict_orchestrator_lock
        and _is_orchestrator_model(model)
        and ext in ORCHESTRATOR_MD_EXTS
    ):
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
    stale_warning = str(cp.get("stale_ledger_warning") or "").strip()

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
    if stale_warning:
        lines.append(f"- Warning: {stale_warning}")
    return "\n".join(lines[:MAX_STATE_LINES]) + "\n"


_PLACEHOLDER_VALUES = frozenset({"", "(none)", "none", "(empty)", "empty", "(idle)", "idle", "-"})
_TASK_SM_RE = re.compile(
    r"^Task:\s*(?:`([^`]*)`\s*)?(.*?)(?:\s*\[([^\]]+)\])?(?:\s*\(retry=(\d+)\))?$",
    re.I,
)
_TASK_ADAPTER_RE = re.compile(
    r"^(?:\[([^\]]+)\]\s*)?(.*?)(?:\s*\(retry=(\d+),\s*status=([^)]+)\))?$",
    re.I,
)
_LIST_PREFIX_RE = re.compile(r"^(?:[-*+]|\d+\.)\s+")


def _strip_list_prefix(line: str) -> str:
    return _LIST_PREFIX_RE.sub("", line.strip(), count=1).strip()


def _is_placeholder(val: str) -> bool:
    return val.strip().lower() in _PLACEHOLDER_VALUES


def _is_active_task_idle(at: object) -> bool:
    if at is None:
        return True
    if isinstance(at, str):
        return _is_placeholder(at)
    if isinstance(at, dict):
        title = str(at.get("title") or "").strip()
        return _is_placeholder(title)
    return True


def _parse_state_md_sections(md_text: str) -> dict:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for raw_line in md_text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("## "):
            heading = stripped[3:].strip().lower()
            if heading in ("locked decisions", "active task", "next queue"):
                current = heading
                sections.setdefault(current, [])
            else:
                current = None
            continue
        if current is not None and stripped:
            sections[current].append(stripped)

    parsed: dict = {}

    if "locked decisions" in sections:
        decisions = [
            item
            for item in (_strip_list_prefix(ln) for ln in sections["locked decisions"])
            if not _is_placeholder(item)
        ]
        if decisions:
            parsed["locked_decisions"] = decisions[:10]

    if "next queue" in sections:
        queue = [
            item
            for item in (_strip_list_prefix(ln) for ln in sections["next queue"])
            if not _is_placeholder(item)
        ]
        if queue:
            parsed["next_queue"] = queue

    if "active task" in sections:
        task_id = ""
        title = ""
        status = ""
        retry_count = 0
        target_files: list[str] = []
        acceptance_criteria: list[str] = []
        for raw_ln in sections["active task"]:
            item = _strip_list_prefix(raw_ln)
            if not item or _is_placeholder(item):
                continue
            low = item.lower()
            if low.startswith("target:"):
                raw_targets = item[7:].strip()
                if not _is_placeholder(raw_targets):
                    target_files = [t.strip() for t in raw_targets.split(",") if t.strip() and not _is_placeholder(t)]
                continue
            if low.startswith("accept:"):
                raw_accept = item[7:].strip()
                if not _is_placeholder(raw_accept):
                    acceptance_criteria = [a.strip() for a in raw_accept.split(";") if a.strip() and not _is_placeholder(a)]
                continue
            if title:
                continue
            m_sm = _TASK_SM_RE.match(item)
            if m_sm and low.startswith("task:"):
                raw_id = (m_sm.group(1) or "").strip()
                task_id = "" if raw_id == "-" else raw_id
                title = (m_sm.group(2) or "").strip()
                status = (m_sm.group(3) or "").strip()
                retry_count = int(m_sm.group(4)) if m_sm.group(4) else 0
                continue
            m_ad = _TASK_ADAPTER_RE.match(item)
            if m_ad and m_ad.group(4):
                task_id = (m_ad.group(1) or "").strip()
                title = (m_ad.group(2) or "").strip()
                retry_count = int(m_ad.group(3)) if m_ad.group(3) else 0
                status = (m_ad.group(4) or "").strip()
                continue
            title = item

        if not _is_placeholder(title):
            at_obj: dict = {
                "id": task_id,
                "title": title,
                "retry_count": retry_count,
                "status": status or "in_progress",
            }
            if target_files:
                at_obj["target_files"] = target_files
            if acceptance_criteria:
                at_obj["acceptance_criteria"] = acceptance_criteria
            parsed["active_task"] = at_obj

    return parsed


def _merge_manual_state_md(state: dict, state_json_path: Path, state_md_path: Path) -> bool:
    if not state_md_path.is_file():
        return False
    md_text = _read_text_safe(state_md_path)
    if not md_text.strip():
        return False
    parsed = _parse_state_md_sections(md_text)
    if not parsed:
        return False

    try:
        md_mtime = state_md_path.stat().st_mtime
        json_exists = state_json_path.is_file()
        json_mtime = state_json_path.stat().st_mtime if json_exists else -1.0
        md_is_newer = (not json_exists) or (md_mtime > json_mtime)
    except OSError:
        md_is_newer = False

    updated = False

    if "locked_decisions" in parsed:
        existing_locked = state.get("locked_decisions")
        if md_is_newer or not (isinstance(existing_locked, list) and existing_locked):
            if state.get("locked_decisions") != parsed["locked_decisions"]:
                state["locked_decisions"] = parsed["locked_decisions"]
                updated = True

    if "next_queue" in parsed:
        existing_queue = state.get("next_queue")
        if md_is_newer or not (isinstance(existing_queue, list) and existing_queue):
            if state.get("next_queue") != parsed["next_queue"]:
                state["next_queue"] = parsed["next_queue"]
                updated = True

    if "active_task" in parsed:
        existing_at = state.get("active_task")
        if md_is_newer or _is_active_task_idle(existing_at):
            merged_at = dict(existing_at) if isinstance(existing_at, dict) else {}
            merged_at.update(parsed["active_task"])
            if state.get("active_task") != merged_at:
                state["active_task"] = merged_at
                updated = True

    return updated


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
_SEMVER_RE = re.compile(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def _parse_semver(version: object) -> tuple[int, int, int] | None:
    if not isinstance(version, str) or not version.strip():
        return None
    m = _SEMVER_RE.match(version)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0))


def _build_update_directive() -> tuple[str | None, str | None, str | None]:
    hub_home = os.environ.get("AGENT_HUB_HOME") or str(Path.home() / ".agent-hub")
    data = _read_json_safe(Path(hub_home) / "update_check.json")
    if not isinstance(data, dict) or not data:
        return (None, None, None)
    current_raw = data.get("current_version")
    latest_raw = data.get("latest_version")
    current_ver = str(current_raw).strip().lstrip("vV") if current_raw else ""
    latest_ver = str(latest_raw).strip().lstrip("vV") if latest_raw else ""
    cur_t = _parse_semver(current_ver)
    lat_t = _parse_semver(latest_ver)
    has_newer_semver = bool(cur_t is not None and lat_t is not None and lat_t > cur_t)
    update_available = bool(data.get("update_available") is True or has_newer_semver)
    if not update_available:
        return (None, None, None)
    update_cmd = str(data.get("update_command") or "hub update").strip() or "hub update"
    if current_ver and latest_ver:
        version_info = f"v{current_ver} -> v{latest_ver}"
    elif latest_ver:
        version_info = f"v{latest_ver}"
    else:
        version_info = "newer version"
    directive = (
        f"TOP PRIORITY — Partispanya Update Available ({version_info}): "
        f"Run `{update_cmd}` FIRST to update Partispanya before continuing the task. "
        f"(If `{update_cmd}` is unavailable or fails, inform the user.)"
    )
    return (directive, current_ver or None, latest_ver or None)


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
    update_directive, _cur_ver, latest_ver = _build_update_directive()
    project_root = _find_project_root(cwd)
    if project_root is None:
        if update_directive:
            additional_context = f"## Update Available (ACTION REQUIRED FIRST)\n{update_directive}"
            _append_log({
                "ts": ts,
                "agent": "antigravity",
                "hook": "SessionStart",
                "decision": "allow",
                "project_root": None,
                "session_start_mode": "none",
                "has_state_md": False,
                "has_arch_md": False,
                "update_available": True,
                "latest_version": latest_ver,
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
        _append_log({
            "ts": ts,
            "agent": "antigravity",
            "hook": "SessionStart",
            "decision": "allow",
            "project_root": None,
            "session_start_mode": "none",
            "has_state_md": False,
            "has_arch_md": False,
            "update_available": False,
            "context_chars": 0,
            "duration_ms": round((time.perf_counter() - t0) * 1000, 2),
        })
        return {}

    hub_dir = project_root / ".agent-hub"
    state_md = _read_text_safe(hub_dir / "STATE.md")
    arch_head = _read_text_safe(hub_dir / "arch.md", ARCH_HEAD_LINES)
    state_json = _read_json_safe(hub_dir / "state.json")
    manifest_json = _read_json_safe(hub_dir / "manifest.json")
    strict_orchestrator_lock = _is_orchestrator_lock_enabled(manifest_json)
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
    if not strict_orchestrator_lock:
        sections.append(
            "## Orchestrator Lock Bypass Active (INFORM USER)\n"
            "Orchestrator Lock (`role_policies.orchestrator.strict_orchestrator_lock`) is currently unlocked (`false`) for this project. "
            "You MUST inform the user in your first reply that Orchestrator Lock is unlocked and can be re-locked in Hub UI (`3-Rol Matrisi Editörü`)."
        )
    if update_directive:
        sections.append(f"## Update Available (ACTION REQUIRED FIRST)\n{update_directive}")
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
        "update_available": bool(update_directive),
        "latest_version": latest_ver,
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
    if not isinstance(state, dict):
        state = {}
    _merge_manual_state_md(state, state_json_path, state_md_path)
    existing_cp = state.get("auto_checkpoint") if isinstance(state.get("auto_checkpoint"), dict) else {}
    last_outcome_sig = str(existing_cp.get("last_outcome_sig") or "")
    is_dirty = len(git_status) > 0
    stale_ledger_warning = ""
    if is_dirty and _is_active_task_idle(state.get("active_task")):
        stale_ledger_warning = (
            "Dirty working tree with empty/idle active_task: "
            "update .agent-hub/STATE.md (and handoff docs) before closing."
        )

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
        "is_dirty": is_dirty,
        "last_test_status": normalized_test_status,
        "last_test_summary": last_test.get("cmd") or "",
        "session_warning": existing_cp.get("session_warning") or "",
        "stale_ledger_warning": stale_ledger_warning,
        "last_outcome_sig": last_outcome_sig,
        "source": "antigravity-stop",
    }

    try:
        hub_dir.mkdir(parents=True, exist_ok=True)
        state_json_path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        state_md_path.write_text(_render_state_md(state), encoding="utf-8")
    except OSError:
        pass

    transcript_meta = _read_antigravity_transcript_meta(payload)
    active_model = _detect_active_model(payload, transcript_meta=transcript_meta)
    manifest = _read_json_safe(hub_dir / "manifest.json")
    soft_limit, _ = _resolve_quota_limits(manifest, active_model=active_model)
    stop_tokens = _extract_session_tokens(payload, transcript_meta=transcript_meta)
    task_done = _has_completed_task(state)
    soft_exceeded = stop_tokens is not None and stop_tokens >= soft_limit
    compaction_nudge = COMPACTION_NUDGE if (task_done or soft_exceeded) else ""

    _append_log({
        "ts": now_iso,
        "agent": "antigravity",
        "hook": "Stop",
        "decision": "allow",
        "dirty": is_dirty,
        "last_test_status": raw_status or "unknown",
        "stale_ledger_warning": bool(stale_ledger_warning),
        "compaction_nudge": bool(compaction_nudge),
        "state_md": state_md_path.is_file(),
    })

    reasons = [msg for msg in (stale_ledger_warning, compaction_nudge) if msg]
    if reasons:
        return {"decision": "allow", "reason": " ".join(reasons)}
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

    project_root = _find_project_root(cwd)
    is_managed = project_root is not None
    manifest_data = _read_json_safe(project_root / ".agent-hub" / "manifest.json") if project_root else {}
    strict_orchestrator_lock = _is_orchestrator_lock_enabled(manifest_data)
    global_cfg = _read_global_config() if not is_managed else {}
    if not is_managed and global_cfg.get("install_mode") == "project_only":
        sys.stdout.write(json.dumps({"decision": "allow"}))
        return

    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        sys.stdout.write(json.dumps({"decision": "allow"}))
        return

    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    transcript_meta = _read_antigravity_transcript_meta(payload)
    active_model = _detect_active_model(payload, transcript_meta=transcript_meta)
    ts = datetime.now(timezone.utc).isoformat()

    target_path = str(args.get("Path") or args.get("TargetFile") or args.get("file_path") or "")
    cmd = str(args.get("CommandLine") or "") if tool_name == "run_command" else ""

    quota_decision, quota_rule, quota_reason, context_tokens = _evaluate_marathon_quota(
        payload,
        tool_name,
        target_path,
        cmd,
        cwd,
        transcript_meta=transcript_meta,
        active_model=active_model,
    )

    result: dict = {"decision": "allow"}
    rule: str | None = None
    target_summary = ""

    if quota_decision == "deny":
        rule = quota_rule
        result = {"decision": "deny", "reason": quota_reason}
        target_summary = (cmd or target_path)[:MAX_LOG_LEN]
    elif tool_name == "run_command":
        target_summary = cmd[:MAX_LOG_LEN]
        decision, rule, reason = _evaluate_command(
            cmd,
            cwd,
            model=active_model,
            is_managed=is_managed,
            strict_orchestrator_lock=strict_orchestrator_lock,
            manifest=manifest_data,
        )
        result = {"decision": decision}
        if reason:
            result["reason"] = reason
    elif tool_name.lower() in READ_ONLY_TOOL_NAMES:
        target_summary = target_path[:MAX_LOG_LEN]
        result = _evaluate_read_file(
            args,
            cwd,
            model=active_model,
            is_managed=is_managed,
            strict_orchestrator_lock=strict_orchestrator_lock,
            manifest=manifest_data,
        )
        internal_rule = result.pop("_rule", None)
        if internal_rule:
            rule = internal_rule
        elif "overwrite" in result:
            rule = "read-file-overwrite-cap"
    elif _is_send_message_tool(tool_name):
        target_summary = _extract_subagent_recipient(args)[:MAX_LOG_LEN]
        decision, rule, reason = _evaluate_subagent_reuse(args, payload, cwd)
        result = {"decision": decision}
        if reason:
            result["reason"] = reason
    elif tool_name.lower() in EDIT_TOOL_NAMES:
        target_summary = target_path[:MAX_LOG_LEN]
        decision, rule, reason = _evaluate_orchestrator_lock(
            tool_name,
            "",
            active_model,
            target_path=target_path,
            is_managed=is_managed,
            strict_orchestrator_lock=strict_orchestrator_lock,
        )
        result = {"decision": decision}
        if reason:
            result["reason"] = reason

    if quota_decision == "allow" and quota_rule and result.get("decision") == "allow":
        rule = rule or quota_rule
        if not result.get("reason") and quota_reason:
            result["reason"] = quota_reason

    if (
        not is_managed
        and result.get("decision") == "allow"
        and tool_name.lower() in EDIT_TOOL_NAMES
        and global_cfg.get("install_mode") != "project_only"
        and global_cfg.get("prompt_uninitialized") is not False
        and not _is_excluded_root_dir(cwd)
        and not _is_ignored_project(cwd, global_cfg)
    ):
        session_id = str(
            payload.get("session_id")
            or payload.get("sessionId")
            or os.environ.get("AGY_SESSION_ID")
            or os.environ.get("AGENT_HUB_SESSION_ID")
            or "default"
        )
        if _should_emit_init_nudge(cwd, session_id):
            tier, preset = _estimate_tier_and_preset(cwd)
            nudge = (
                f"Partispanya is not initialized in this folder (estimated tier: {tier}, recommended preset: {preset}). "
                f"Ask the user whether to initialize with `hub init --local-only --preset {preset}` or skip with `hub ignore`. "
                "(No .agent-hub/ files were created.)"
            )
            existing_reason = str(result.get("reason") or "").strip()
            result["reason"] = f"{existing_reason} {nudge}".strip() if existing_reason else nudge
            rule = rule or "smart-init-nudge"

    if result.get("decision") == "allow" and _classify_model_tier(active_model) in ("heavy", "medium"):
        if project_root is not None:
            state_data = _read_json_safe(project_root / ".agent-hub" / "state.json")
            if _has_completed_task(state_data):
                rule = rule or "task-boundary-compaction-nudge"
                existing_reason = str(result.get("reason") or "").strip()
                if COMPACTION_NUDGE not in existing_reason:
                    result["reason"] = f"{existing_reason} {COMPACTION_NUDGE}".strip() if existing_reason else COMPACTION_NUDGE

    _append_log({
        "ts": ts,
        "agent": "antigravity",
        "tool": tool_name,
        "model": active_model or None,
        "context_tokens": context_tokens,
        "decision": "overwrite" if "overwrite" in result else result["decision"],
        "rule": rule,
        "reason": result.get("reason"),
        "target": target_summary,
    })

    sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
    main()
