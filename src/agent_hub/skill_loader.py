"""Lazy skill index, keyword matcher, and bounded single-skill loader.

Never loads full SKILL.md bodies when listing or matching skills.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Iterable

from agent_hub.config import normalize_path

SKILLS_DIRS_ENV = "AGENT_HUB_SKILLS_DIRS"
DEFAULT_SKILL_ROOTS: tuple[Path, ...] = (
    Path("~/Documents/agent-skills/skills"),
    Path("~/.agents/skills"),
    Path("~/.gemini/config/skills"),
)

_FRONTMATTER_SCAN_MAX_LINES = 60
_HEADER_LINE_MAX_CHARS = 4096
_DEFAULT_BODY_MAX_LINES = 120


def _bundled_skills_root() -> Path | None:
    """Return bundled skills root (installed wheel or source checkout) if present."""
    package_dir = Path(__file__).resolve().parent
    installed_dir = package_dir / "skills"
    if installed_dir.is_dir():
        return installed_dir
    source_dir = package_dir.parents[1] / "skills"
    if source_dir.is_dir():
        return source_dir
    return None


def _resolve_skill_roots(extra_dirs: Iterable[str | Path] | None = None) -> list[Path]:
    """Build ordered, deduplicated list of existing skill root directories."""
    candidates: list[Path] = []

    env_raw = os.environ.get(SKILLS_DIRS_ENV, "")
    if env_raw.strip():
        for part in env_raw.split(";"):
            cleaned = part.strip()
            if cleaned:
                candidates.append(Path(cleaned).expanduser())

    if extra_dirs:
        for item in extra_dirs:
            if item is None:
                continue
            cleaned = str(item).strip()
            if cleaned:
                candidates.append(Path(cleaned).expanduser())

    candidates.extend(p.expanduser() for p in DEFAULT_SKILL_ROOTS)
    bundled = _bundled_skills_root()
    if bundled is not None:
        candidates.append(bundled)

    seen: set[str] = set()
    resolved: list[Path] = []
    for path in candidates:
        try:
            real = path.resolve()
            if not real.is_dir():
                continue
            key = normalize_path(real)
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        resolved.append(real)
    return resolved


def _strip_quotes(value: str) -> str:
    val = value.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
        return val[1:-1].strip()
    return val


def _read_bounded_line(fh: Any, max_chars: int = _HEADER_LINE_MAX_CHARS) -> tuple[str, bool, bool]:
    """Read up to ``max_chars`` characters from the next line without buffering huge lines.

    Returns ``(line_text, eof, truncated)`` with trailing CR/LF stripped.
    When ``truncated`` is True, the caller decides whether to discard the remainder.
    """
    chunk = fh.readline(max_chars + 1)
    if chunk == "":
        return "", True, False
    if chunk.endswith("\n") or len(chunk) <= max_chars:
        return chunk.rstrip("\r\n"), False, False
    return chunk[:max_chars].rstrip("\r\n"), False, True


def _discard_line_remainder(fh: Any, chunk_chars: int = _HEADER_LINE_MAX_CHARS) -> None:
    """Consume the rest of an oversized line in bounded chunks."""
    while True:
        discard = fh.readline(chunk_chars)
        if discard == "" or discard.endswith("\n"):
            return


def _parse_frontmatter_lines(fm_lines: list[str]) -> tuple[str, str]:
    """Extract ``(name, description)`` from collected YAML frontmatter lines."""
    name = ""
    description = ""
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        stripped = line.strip()
        if ":" in stripped and not line.startswith((" ", "\t")):
            key, raw_val = stripped.split(":", 1)
            key = key.strip().lower()
            val = raw_val.strip()
            if key == "name" and val:
                name = _strip_quotes(val)
            elif key == "description":
                if val in {">", "|", ">-", "|-", ">+", "|+"}:
                    collected: list[str] = []
                    j = i + 1
                    while j < len(fm_lines) and (
                        fm_lines[j].startswith((" ", "\t")) or not fm_lines[j].strip()
                    ):
                        piece = fm_lines[j].strip()
                        if piece:
                            collected.append(piece)
                        j += 1
                    description = " ".join(collected)
                    i = j - 1
                else:
                    description = _strip_quotes(val)
        i += 1
    return name, description


def _extract_body_description(line: str) -> str:
    stripped = line.strip()
    if not stripped:
        return ""
    if stripped.startswith("#"):
        return stripped.lstrip("#").strip()
    return stripped


def _parse_skill_header(skill_md: Path) -> tuple[str, str]:
    """Read only the bounded header/frontmatter of SKILL.md to extract (name, description)."""
    fallback_name = skill_md.parent.name
    name = ""
    description = ""

    try:
        with skill_md.open("r", encoding="utf-8", errors="replace") as fh:
            first_line, eof, first_truncated = _read_bounded_line(fh)
            if eof:
                return fallback_name, ""

            if not first_truncated and first_line.strip() == "---":
                fm_lines: list[str] = []
                closed = False
                lines_read = 1
                while lines_read < _FRONTMATTER_SCAN_MAX_LINES:
                    line, eof, truncated = _read_bounded_line(fh)
                    if eof:
                        break
                    lines_read += 1
                    if not truncated and line.strip() == "---":
                        closed = True
                        name, description = _parse_frontmatter_lines(fm_lines)
                        break
                    fm_lines.append(line)
                    if truncated:
                        _discard_line_remainder(fh)

                if closed:
                    if not description:
                        while lines_read < _FRONTMATTER_SCAN_MAX_LINES:
                            line, eof, truncated = _read_bounded_line(fh)
                            if eof:
                                break
                            lines_read += 1
                            description = _extract_body_description(line)
                            if description:
                                break
                            if truncated:
                                _discard_line_remainder(fh)
                else:
                    # Match legacy behavior when frontmatter lacks a closing delimiter.
                    description = _extract_body_description(first_line)
            else:
                description = _extract_body_description(first_line)
                lines_read = 1
                if not description and first_truncated:
                    _discard_line_remainder(fh)
                while not description and lines_read < _FRONTMATTER_SCAN_MAX_LINES:
                    line, eof, truncated = _read_bounded_line(fh)
                    if eof:
                        break
                    lines_read += 1
                    description = _extract_body_description(line)
                    if not description and truncated:
                        _discard_line_remainder(fh)
    except OSError:
        return fallback_name, ""

    if not name:
        name = fallback_name

    return name, description


def _iter_skill_files(root: Path) -> list[Path]:
    """Find SKILL.md files under a root directory (direct or nested)."""
    found: list[Path] = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and d != "node_modules"
            )
            if "SKILL.md" in filenames:
                found.append(Path(dirpath) / "SKILL.md")
    except OSError:
        return []
    return found


def list_skills_index(extra_dirs: Iterable[str | Path] | None = None) -> list[dict[str, str]]:
    """Return lazy index entries (`name`, `description`, `path`) for all discoverable skills.

    Reads only YAML frontmatter / first line of each SKILL.md.
    """
    roots = _resolve_skill_roots(extra_dirs)
    seen_names: set[str] = set()
    entries: list[dict[str, str]] = []

    for root in roots:
        for skill_md in _iter_skill_files(root):
            name, description = _parse_skill_header(skill_md)
            key = name.strip().lower()
            if not key or key in seen_names:
                continue
            seen_names.add(key)
            entries.append(
                {
                    "name": name,
                    "description": description,
                    "path": str(skill_md.resolve()),
                }
            )

    entries.sort(key=lambda item: item["name"].lower())
    return entries


def _tokenize(text: str) -> list[str]:
    return [tok for tok in re.split(r"[^a-z0-9]+", text.lower()) if len(tok) >= 2]


def match_skills(
    query: str,
    limit: int = 3,
    extra_dirs: Iterable[str | Path] | None = None,
) -> list[dict[str, Any]]:
    """Match skills by keyword overlap against `name` and `description`."""
    cleaned = (query or "").strip().lower()
    if not cleaned or limit <= 0:
        return []

    tokens = _tokenize(cleaned)
    if not tokens:
        tokens = [cleaned]

    index = list_skills_index(extra_dirs)
    scored: list[tuple[int, dict[str, str]]] = []

    for entry in index:
        name_l = entry["name"].lower()
        desc_l = entry["description"].lower()
        name_tokens = set(_tokenize(name_l))
        desc_tokens = set(_tokenize(desc_l))

        score = 0
        if cleaned == name_l:
            score += 20
        elif cleaned in name_l:
            score += 10
        elif cleaned in desc_l:
            score += 5

        for tok in tokens:
            if tok in name_tokens:
                score += 6
            elif tok in name_l:
                score += 4
            if tok in desc_tokens:
                score += 3
            elif tok in desc_l:
                score += 1

        if score > 0:
            scored.append((score, entry))

    scored.sort(key=lambda pair: (-pair[0], pair[1]["name"].lower()))
    results: list[dict[str, Any]] = []
    for score, entry in scored[:limit]:
        results.append(
            {
                "name": entry["name"],
                "description": entry["description"],
                "path": entry["path"],
                "score": score,
            }
        )
    return results


def load_skill_body(
    name: str,
    max_lines: int = _DEFAULT_BODY_MAX_LINES,
    extra_dirs: Iterable[str | Path] | None = None,
) -> dict[str, Any]:
    """Lazily load the body of a single requested skill, capped at `max_lines`."""
    target = (name or "").strip().lower()
    cap = max(1, int(max_lines))

    if not target:
        return {
            "found": False,
            "name": name,
            "description": "",
            "path": None,
            "body": "",
            "total_lines": 0,
            "returned_lines": 0,
            "truncated": False,
            "error": "Empty skill name.",
        }

    matched_entry: dict[str, str] | None = None
    for entry in list_skills_index(extra_dirs):
        if entry["name"].lower() == target or Path(entry["path"]).parent.name.lower() == target:
            matched_entry = entry
            break

    if matched_entry is None:
        return {
            "found": False,
            "name": name,
            "description": "",
            "path": None,
            "body": "",
            "total_lines": 0,
            "returned_lines": 0,
            "truncated": False,
            "error": f"Skill not found: {name}",
        }

    skill_path = Path(matched_entry["path"])
    try:
        lines = skill_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return {
            "found": False,
            "name": matched_entry["name"],
            "description": matched_entry["description"],
            "path": str(skill_path),
            "body": "",
            "total_lines": 0,
            "returned_lines": 0,
            "truncated": False,
            "error": f"Failed to read skill file: {exc}",
        }

    total_lines = len(lines)
    truncated = total_lines > cap
    sliced = lines[:cap]
    body = "\n".join(sliced)
    if truncated:
        body += f"\n...[truncated: showing {cap}/{total_lines} lines]"

    return {
        "found": True,
        "name": matched_entry["name"],
        "description": matched_entry["description"],
        "path": str(skill_path),
        "body": body,
        "total_lines": total_lines,
        "returned_lines": len(sliced),
        "truncated": truncated,
    }


ORCHESTRATION_SKILL_NAME = "multi-agent-orchestration"

PLATFORM_SKILL_RELATIVE_DIRS: dict[str, str] = {
    "antigravity": ".gemini/config/skills",
    "codex": ".codex/skills",
    "claude": ".claude/skills",
    "qwen": ".agents/skills",
}


def get_bundled_skill_path(skill_name: str = ORCHESTRATION_SKILL_NAME) -> Path:
    """Return path to a bundled skill SKILL.md in source or installed layouts."""
    package_dir = Path(__file__).resolve().parent
    installed_path = package_dir / "skills" / skill_name / "SKILL.md"
    if installed_path.is_file():
        return installed_path
    return package_dir.parents[1] / "skills" / skill_name / "SKILL.md"


def get_platform_skill_target(
    platform: str,
    skill_name: str = ORCHESTRATION_SKILL_NAME,
    home_dir: str | Path | None = None,
) -> Path:
    """Resolve target SKILL.md path for a supported platform."""
    plat_key = (platform or "").strip().lower()
    if plat_key not in PLATFORM_SKILL_RELATIVE_DIRS:
        valid = ", ".join(sorted(PLATFORM_SKILL_RELATIVE_DIRS))
        raise ValueError(f"Unsupported platform {platform!r}; expected one of: {valid}")
    if home_dir is not None:
        base = Path(home_dir).expanduser()
    else:
        env_home = os.environ.get("HOME") or os.environ.get("USERPROFILE")
        base = Path(env_home).expanduser() if env_home else Path.home()
    return base / PLATFORM_SKILL_RELATIVE_DIRS[plat_key] / skill_name / "SKILL.md"


def install_orchestration_skill(
    platform: str,
    home_dir: str | Path | None = None,
    source_path: str | Path | None = None,
) -> Path:
    """Safely copy the bundled orchestration skill to one platform's skill directory.

    Only writes `<platform_skills_dir>/multi-agent-orchestration/SKILL.md` and
    makes a unique `.bak` copy first when replacing different existing content.
    """
    src = Path(source_path) if source_path is not None else get_bundled_skill_path(ORCHESTRATION_SKILL_NAME)
    if not src.is_file():
        raise FileNotFoundError(f"Bundled skill not found: {src}")
    dest = get_platform_skill_target(platform, skill_name=ORCHESTRATION_SKILL_NAME, home_dir=home_dir)
    dest.parent.mkdir(parents=True, exist_ok=True)
    src_bytes = src.read_bytes()
    if dest.is_file():
        old_bytes = dest.read_bytes()
        if old_bytes != src_bytes:
            backup_fd, _backup_path = tempfile.mkstemp(
                prefix=f"{dest.name}.", suffix=".bak", dir=dest.parent
            )
            with os.fdopen(backup_fd, "wb") as backup_file:
                backup_file.write(old_bytes)
    shutil.copyfile(src, dest)
    return dest
