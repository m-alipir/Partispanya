// Shared shell command guard rules for Codex (PreToolUse) and OpenCode (execute.before).
// Pure ESM module using only Node.js built-ins (zero external dependencies).

import fs from "node:fs";
import path from "node:path";

export const READ_MAX_BYTES = 16 * 1024; // 16 KB

const READ_CMD_RE = /^(?:get-content|gc|type|cat)(?=\s|$)/i;
const MULTI_PATH_COMMA_RE = /^(?:get-content|gc)\s+(?:(?:-path|-literalpath)\s+)?[^\s-|]+,/i;
const PLUGIN_CACHE_RE = /(?:^|[\s"'\\/])\.codex[\\/]plugins[\\/]cache(?=$|[\s"'\\/])/i;
const SLEEP_CMD_RE = /^(?:start-sleep|sleep)(?=\s|$)/i;
const TIMEOUT_T_RE = /^timeout(?:\.exe)?\s+\/t(?=\s|$)/i;
const RG_CMD_RE = /^rg(?:\.exe)?(?=\s|$)/i;
const RG_BOUNDED_FLAG_RE = /(?:^|\s)(?:-m\s*\d+|--max-count(?:=|\s+)\d+|--version|--help)(?=\s|$)/i;
const SELECT_FIRST_RE = /\bselect(?:-object)?\b[^|;\r\n]*\s-first\s+\d+\b/i;
const LINE_LIMIT_INLINE_RE = /(?:^|\s)(?:-totalcount|-tail|-head)(?:\s+|=)\d+\b/i;
const LINE_LIMIT_PIPE_RE = /^(?:select(?:-object)?\b[^|]*\s-(?:first|last)\s+\d+|head(?:\s|$)|tail(?:\s|$))/i;
const DOWNLOAD_CMD_RE = /^(?:curl(?:\.exe)?|invoke-webrequest|iwr)(?=\s|$)/i;
const DOWNLOAD_OUTFILE_RE = /(?:^|\s)(?:-o\b|--output\b|-outfile\b|-O\b|--remote-name\b|-I\b|--head\b)/i;
const MEDIA_EXT_RE = /\.(?:ts|mp4|m4s|m4a|mkv|mov|webm|ogg|opus|mp3|wav|flac|aac|png|jpe?g|webp|gif|avif|bmp|ico|pdf|zip|bin)(?:[?#][^\s"']*)?(?=$|[\s"'])/i;

/**
 * Replaces single- and double-quoted string literal contents with empty quotes
 * so tokens inside search patterns or echo messages do not trigger false positives.
 */
function stripQuotedLiterals(command) {
  let out = "";
  let quote = null;
  for (let i = 0; i < command.length; i++) {
    const ch = command[i];
    const prev = i > 0 ? command[i - 1] : "";
    if (quote) {
      // PowerShell backtick or POSIX backslash escape
      if (ch === quote && prev !== "`" && prev !== "\\") {
        out += quote;
        quote = null;
      }
      continue;
    }
    if (ch === "'" || ch === '"') {
      quote = ch;
      out += ch;
      continue;
    }
    out += ch;
  }
  return out;
}

/**
 * Splits a shell command into statement groups (respecting quotes) without
 * splitting on pipes, so pipeline filters like `| Select-Object -First 40` stay attached.
 */
function splitStatements(command) {
  const statements = [];
  let current = "";
  let quote = null;
  for (let i = 0; i < command.length; i++) {
    const ch = command[i];
    const next = i + 1 < command.length ? command[i + 1] : "";
    const prev = i > 0 ? command[i - 1] : "";
    if (quote) {
      current += ch;
      if (ch === quote && prev !== "`" && prev !== "\\") {
        quote = null;
      }
      continue;
    }
    if (ch === "'" || ch === '"') {
      quote = ch;
      current += ch;
      continue;
    }
    if (ch === ";" || ch === "\r" || ch === "\n" || ch === "{" || ch === "}") {
      const trimmed = current.trim();
      if (trimmed) statements.push(trimmed);
      current = "";
      continue;
    }
    if ((ch === "&" && next === "&") || (ch === "|" && next === "|")) {
      const trimmed = current.trim();
      if (trimmed) statements.push(trimmed);
      current = "";
      i += 1;
      continue;
    }
    current += ch;
  }
  const trimmed = current.trim();
  if (trimmed) statements.push(trimmed);
  return statements;
}

/**
 * Splits a single statement on unquoted pipe characters `|`.
 */
function splitPipes(statement) {
  const stages = [];
  let current = "";
  let quote = null;
  for (let i = 0; i < statement.length; i++) {
    const ch = statement[i];
    const prev = i > 0 ? statement[i - 1] : "";
    if (quote) {
      current += ch;
      if (ch === quote && prev !== "`" && prev !== "\\") {
        quote = null;
      }
      continue;
    }
    if (ch === "'" || ch === '"') {
      quote = ch;
      current += ch;
      continue;
    }
    if (ch === "|") {
      const trimmed = current.trim().replace(/^(?:&|\.|do|then|else)\s+/i, "").trim();
      if (trimmed) stages.push(trimmed);
      current = "";
      continue;
    }
    current += ch;
  }
  const trimmed = current.trim().replace(/^(?:&|\.|do|then|else)\s+/i, "").trim();
  if (trimmed) stages.push(trimmed);
  return stages;
}

/**
 * Splits a quote-stripped shell command into individual command segments.
 */
function splitSegments(stripped) {
  return stripped
    .split(/(?:&&|\|\||[;|\r\n(){}])+/)
    .map((seg) => seg.trim().replace(/^(?:&|\.|do|then|else)\s+/i, "").trim())
    .filter(Boolean);
}

/**
 * Extracts the target file path from a single Get-Content/gc/type/cat stage.
 */
function extractReadTarget(rawStage) {
  const tokens = rawStage.match(/"[^"]*"|'[^']*'|\S+/g);
  if (!tokens || tokens.length < 2) return null;

  for (let i = 1; i < tokens.length; i++) {
    const tok = tokens[i];
    const lower = tok.toLowerCase();
    if (lower === "-path" || lower === "-literalpath") {
      if (i + 1 < tokens.length) {
        return tokens[i + 1].replace(/^["']|["']$/g, "");
      }
      return null;
    }
    if (tok.startsWith("-")) {
      // Skip value-bearing flags
      if (
        lower === "-totalcount" ||
        lower === "-tail" ||
        lower === "-head" ||
        lower === "-readcount" ||
        lower === "-encoding" ||
        lower === "-delimiter" ||
        lower === "-filter" ||
        lower === "-include" ||
        lower === "-exclude"
      ) {
        i += 1;
      }
      continue;
    }
    return tok.replace(/^["']|["']$/g, "");
  }
  return null;
}

/**
 * Returns true if the given path points to an existing regular file > READ_MAX_BYTES.
 */
function isLargeFile(target, cwd) {
  if (!target || /[*?]/.test(target)) return false;
  try {
    const resolved = path.isAbsolute(target) ? target : path.resolve(cwd || process.cwd(), target);
    const stat = fs.statSync(resolved);
    return stat.isFile() && stat.size > READ_MAX_BYTES;
  } catch {
    return false;
  }
}

/**
 * Evaluates a shell command string against token-guard blocking rules.
 * @param {string} command
 * @param {{ cwd?: string }} [options]
 * @returns {{ blocked: boolean, rule?: string, reason?: string }}
 */
export function evaluateShellCommand(command, options = {}) {
  if (typeof command !== "string" || !command.trim()) {
    return { blocked: false };
  }

  const cwd = options.cwd || process.cwd();

  // Rule 1: Block reads/references into .codex\plugins\cache
  if (PLUGIN_CACHE_RE.test(command)) {
    return {
      blocked: true,
      rule: "codex-plugin-cache",
      reason:
        "Blocked access to .codex\\plugins\\cache. Do not read cached plugin bundles directly.",
    };
  }

  const stripped = stripQuotedLiterals(command);
  const segments = splitSegments(stripped);

  // Rule 2: Block Start-Sleep / sleep / timeout /t polling loops or waits
  for (const seg of segments) {
    if (SLEEP_CMD_RE.test(seg) || TIMEOUT_T_RE.test(seg)) {
      return {
        blocked: true,
        rule: "sleep-polling",
        reason:
          "Blocked Start-Sleep/sleep/timeout /t polling wait. Use reactive notifications or explicit async timeouts instead.",
      };
    }
  }

  // Rule 3: Block multiple/chained Get-Content / gc / type / cat in one command
  let readCount = 0;
  for (const seg of segments) {
    if (READ_CMD_RE.test(seg)) {
      readCount += 1;
      if (MULTI_PATH_COMMA_RE.test(seg)) {
        return {
          blocked: true,
          rule: "multi-file-read",
          reason:
            "Blocked multi-file Get-Content/gc command. Read a single targeted line range or filter with rg/Select-String.",
        };
      }
    }
  }
  if (readCount >= 2) {
    return {
      blocked: true,
      rule: "chained-file-read",
      reason:
        `Blocked chained/multiple file read commands (${readCount}x Get-Content/gc/type/cat). Use rg/Select-String or a single bounded read.`,
    };
  }

  // Pipeline-aware rules (evaluate against raw statements so paths & URLs remain intact)
  const statements = splitStatements(command);
  for (const stmt of statements) {
    const stages = splitPipes(stmt);
    for (let i = 0; i < stages.length; i++) {
      const stage = stages[i];
      const stageStripped = stripQuotedLiterals(stage);
      const downstream = stages.slice(i + 1).map((s) => stripQuotedLiterals(s));

      // Rule 4 (a): Block unbounded Get-Content/gc/type/cat on files > 16KB
      if (READ_CMD_RE.test(stageStripped)) {
        const hasInlineLimit = LINE_LIMIT_INLINE_RE.test(stageStripped);
        const hasPipeLimit = downstream.some((s) => LINE_LIMIT_PIPE_RE.test(s));
        if (!hasInlineLimit && !hasPipeLimit) {
          const target = extractReadTarget(stage);
          if (isLargeFile(target, cwd)) {
            return {
              blocked: true,
              rule: "unbounded-file-read",
              reason:
                `Blocked unbounded read of large file (>16KB): ${target}. Add -TotalCount/-Tail or pipe to Select-Object -First / head / tail.`,
            };
          }
        }
      }

      // Rule 5 (b): Block raw rg without -m / --max-count / Select-Object -First
      if (RG_CMD_RE.test(stageStripped)) {
        const hasBoundFlag = RG_BOUNDED_FLAG_RE.test(stageStripped);
        const hasSelectFirst = downstream.some((s) => SELECT_FIRST_RE.test(s));
        if (!hasBoundFlag && !hasSelectFirst) {
          return {
            blocked: true,
            rule: "unbounded-rg",
            reason:
              "Blocked unbounded rg command. Add -m/--max-count or pipe to Select-Object -First.",
          };
        }
      }

      // Rule 6 (c): Block curl / Invoke-WebRequest dumping media directly to stdout
      if (DOWNLOAD_CMD_RE.test(stageStripped)) {
        const hasOutFile = DOWNLOAD_OUTFILE_RE.test(stageStripped);
        if (!hasOutFile && MEDIA_EXT_RE.test(stage)) {
          return {
            blocked: true,
            rule: "media-to-stdout",
            reason:
              "Blocked downloading binary/media file directly to stdout. Specify -o / -OutFile.",
          };
        }
      }
    }
  }

  return { blocked: false };
}
