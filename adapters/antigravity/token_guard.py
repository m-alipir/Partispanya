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
import sys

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


def _evaluate_command(command: str, cwd: str) -> tuple[str, str | None, str | None]:
    """Returns (decision, rule, reason)."""
    if not command.strip():
        return ("allow", None, None)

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


def main() -> None:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            sys.stdout.write(json.dumps({"decision": "allow"}))
            return
        payload = json.loads(raw)
    except Exception:
        sys.stdout.write(json.dumps({"decision": "allow"}))
        return

    tool_call = payload.get("toolCall") if isinstance(payload, dict) else None
    if not isinstance(tool_call, dict):
        sys.stdout.write(json.dumps({"decision": "allow"}))
        return

    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    cwd = str(payload.get("cwd") or os.getcwd())
    ts = datetime.now(timezone.utc).isoformat()

    result: dict = {"decision": "allow"}
    rule: str | None = None
    target_summary = ""

    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or "")
        target_summary = cmd[:MAX_LOG_LEN]
        decision, rule, reason = _evaluate_command(cmd, cwd)
        result = {"decision": decision}
        if reason:
            result["reason"] = reason
    elif tool_name == "read_file":
        target_summary = str(args.get("Path") or "")[:MAX_LOG_LEN]
        result = _evaluate_read_file(args, cwd)
        if "overwrite" in result:
            rule = "read-file-overwrite-cap"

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
