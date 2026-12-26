// Shared shell command guard rules for Codex (PreToolUse) and OpenCode (execute.before).
// Pure ESM module using only Node.js built-ins (zero external dependencies).

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export const READ_MAX_BYTES = 16 * 1024; // 16 KB

export const DEFAULT_ORCHESTRATOR_MODELS = [
  "gpt-6.3-astra",
  "gpt-6.2-sol",
  "gpt-6.1-terra",
];
export const DEFAULT_WORKER_MODELS = ["gpt-6-luna"];

export const QUOTA_THRESHOLDS = {
  small: 45000,
  medium: 60000,
  large: 80000,
};
export const MARATHON_TTL_MINUTES = 45;

export const EDIT_TOOLS = new Set([
  "apply_patch",
  "write_file",
  "edit_file",
  "replace_file_content",
  "multi_replace_file_content",
  "create_file",
]);

const HEAVY_TEST_CMD_RE =
  /\b(?:pytest|py\.test|python(?:3)?(?:\.exe)?\s+-m\s+pytest|npm(?:\.cmd|\.exe)?\s+(?:run\s+)?test|pnpm(?:\.cmd|\.exe)?\s+(?:run\s+)?test|yarn(?:\.cmd|\.exe)?\s+test|npx(?:\.cmd|\.exe)?\s+(?:vitest|jest|playwright)|cargo(?:\.exe)?\s+test|go(?:\.exe)?\s+test|dotnet(?:\.exe)?\s+test|mvn(?:\.cmd|\.bat)?\s+test|gradle(?:\.bat)?\s+test)\b/i;
const DIRECT_EDIT_CMD_RE =
  /^(?:set-content|add-content|out-file|clear-content|new-item|remove-item|move-item|copy-item|tee|touch|apply_patch)(?=\s|$)|\bsed\s+-i\b|\bperl\s+-i\b|\bgit\s+(?:commit|push|reset|checkout|merge|rebase|cherry-pick|stash)\b/i;
const REDIRECT_WRITE_RE = /(?:^|[^>&12])>{1,2}\s*(?!&|\/dev\/null\b|\$null\b)\S+/i;
const OMO_LOOP_RE = /\bomo\b|\boh-my-opencode\b|--(?:loop|infinite|marathon)\b/i;
const RECOVERY_CMD_RE =
  /^(?:hub(?:\.exe)?\s+(?:handoff|state|doctor|pause)|git(?:\.exe)?\s+(?:status|diff))(?=\s|$)/i;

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

const MAX_UNWRAP_DEPTH = 4;
const SHELL_WRAPPER_RE =
  /^(?:"[^"]*[\\/])?(pwsh|powershell|cmd|bash|sh)(?:\.exe)?"?\s+(.+)$/i;
const PROTECTED_SELF_MOD_RE =
  /(?:^|[\s"'`=(;,\\/])(?:\.codex[\\/]+|\.claude[\\/]+|\.agent-hub[\\/]+(?:config|manifest)\b|adapters[\\/]+|AGENTS\.md(?=$|[\s"'`);,|&]))/i;
const SELF_MOD_REDIRECT_RE =
  /(?:^|[^>&12])>{1,2}\s*(?!&|\/dev\/null\b|\$null\b)(?:"([^"]+)"|'([^']+)'|([^\s;|&]+))/gi;
const SELF_MOD_WRITER_CMD_RE =
  /^(?:out-file|set-content|add-content|clear-content|tee|tee-object)(?=\s|$)/i;
const INLINE_SCRIPT_CMD_RE =
  /^(?:python(?:3)?|node)(?:\.exe)?\s+(?:-[a-zA-Z]+\s+)*(?:-c|-e|--eval)(?=\s|$)/i;
const INLINE_WRITE_HINT_RE =
  /(?:writeFile|appendFile|createWriteStream|unlink|rmSync|rmdir|rename|copyFile|write_text|write_bytes|os\.remove|os\.replace|os\.unlink|shutil\.|truncate|open\s*\([^)]*,\s*['"][^'"]*[wax+])/i;

function unquoteShellPayload(raw) {
  const s = String(raw || "").trim();
  if (s.length >= 2) {
    const first = s[0];
    const last = s[s.length - 1];
    if (first === '"' && last === '"') {
      return s
        .slice(1, -1)
        .replace(/\\"/g, '"')
        .replace(/""/g, '"')
        .replace(/`"/g, '"');
    }
    if (first === "'" && last === "'") {
      return s.slice(1, -1).replace(/''/g, "'");
    }
  }
  return s;
}

/**
 * Recursively unwraps nested shell wrappers (pwsh/powershell -Command, cmd /c, bash -c, sh -c)
 * up to depth 4 so guard rules inspect the underlying command.
 */
export function unwrapShellCommand(cmd, depth = 0) {
  if (typeof cmd !== "string") return "";
  const trimmed = cmd.trim();
  if (!trimmed || depth >= MAX_UNWRAP_DEPTH) return trimmed;

  const match = SHELL_WRAPPER_RE.exec(trimmed);
  if (!match) return trimmed;

  const shell = match[1].toLowerCase();
  const rest = match[2];
  let inner = null;

  if (shell === "pwsh" || shell === "powershell") {
    const flagMatch = /(?:^|\s)(?:-command|-c)\s+([\s\S]+)$/i.exec(rest);
    if (flagMatch) inner = flagMatch[1];
  } else if (shell === "cmd") {
    const flagMatch = /^(?:\/[a-z]\s+)*\/c\s+([\s\S]+)$/i.exec(rest);
    if (flagMatch) inner = flagMatch[1];
  } else if (shell === "bash" || shell === "sh") {
    const flagMatch = /^(?:-[a-zA-Z]*l?[a-zA-Z]*\s+)*-[a-zA-Z]*c\s+([\s\S]+)$/i.exec(rest);
    if (flagMatch) inner = flagMatch[1];
  }

  if (inner === null) return trimmed;
  const unquoted = unquoteShellPayload(inner);
  if (!unquoted || unquoted === trimmed) return trimmed;
  return unwrapShellCommand(unquoted, depth + 1);
}

/**
 * Blocks redirections, PowerShell/POSIX file writers, or inline script writers targeting
 * protected guard/agent config paths (.codex/, .claude/, .agent-hub/config, .agent-hub/manifest,
 * adapters/, AGENTS.md).
 */
export function evaluateSelfModificationLock(cmd) {
  if (typeof cmd !== "string" || !cmd.trim()) return { blocked: false };

  const candidates = [cmd.trim()];
  const unwrapped = unwrapShellCommand(cmd);
  if (unwrapped && unwrapped !== candidates[0]) {
    candidates.push(unwrapped);
  }

  for (const candidate of candidates) {
    const statements = splitStatements(candidate);
    for (const stmt of statements) {
      // 1. Redirections (> or >>) targeting protected paths
      SELF_MOD_REDIRECT_RE.lastIndex = 0;
      let redirMatch;
      while ((redirMatch = SELF_MOD_REDIRECT_RE.exec(stmt)) !== null) {
        const target = redirMatch[1] || redirMatch[2] || redirMatch[3] || "";
        if (PROTECTED_SELF_MOD_RE.test(target)) {
          return {
            blocked: true,
            rule: "self-modification-lock",
            reason: `Blocked by self-modification-lock: redirection writes to protected path '${target}'.`,
          };
        }
      }

      // 2. Writer commands (Out-File, Set-Content, Add-Content, Clear-Content, tee) and inline writers
      const stages = splitPipes(stmt);
      for (const stage of stages) {
        const stageTrim = stage.trim();
        if (SELF_MOD_WRITER_CMD_RE.test(stageTrim) && PROTECTED_SELF_MOD_RE.test(stageTrim)) {
          return {
            blocked: true,
            rule: "self-modification-lock",
            reason: "Blocked by self-modification-lock: file write command targets protected config/guard path.",
          };
        }
        if (
          INLINE_SCRIPT_CMD_RE.test(stageTrim) &&
          PROTECTED_SELF_MOD_RE.test(stageTrim) &&
          INLINE_WRITE_HINT_RE.test(stageTrim)
        ) {
          return {
            blocked: true,
            rule: "self-modification-lock",
            reason: "Blocked by self-modification-lock: inline script writes to protected config/guard path.",
          };
        }
      }
    }
  }

  return { blocked: false };
}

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

function normalizeModelList(value, fallback) {
  if (typeof value === "string" && value.trim()) {
    const parts = value
      .split(",")
      .map((item) => item.trim().toLowerCase())
      .filter(Boolean);
    if (parts.length > 0) return parts;
  }
  if (Array.isArray(value)) {
    const cleaned = value
      .flatMap((item) => (typeof item === "string" ? item.split(",") : []))
      .map((item) => item.trim().toLowerCase())
      .filter(Boolean);
    if (cleaned.length > 0) return cleaned;
  }
  return fallback.map((item) => item.toLowerCase());
}

function isHomeDir(dirPath) {
  const home = path.resolve(os.homedir());
  const target = path.resolve(dirPath);
  if (process.platform === "win32") {
    return target.toLowerCase() === home.toLowerCase();
  }
  return target === home;
}

function isRecoveryCommand(command) {
  if (typeof command !== "string" || !command.trim()) return false;
  const stripped = stripQuotedLiterals(command);
  const segments = splitSegments(stripped);
  if (segments.length === 0) return false;
  return segments.every((seg) => RECOVERY_CMD_RE.test(seg));
}

/**
 * Walks up from cwd looking for `.agent-hub/manifest.json`, skipping os.homedir().
 */
export function findProjectManifest(cwd) {
  if (process.env.PARTISPANYA_DISABLED === "1") return null;
  let dir = path.resolve(cwd || process.cwd());
  for (let i = 0; i < 20; i++) {
    if (!isHomeDir(dir)) {
      const manifestPath = path.join(dir, ".agent-hub", "manifest.json");
      try {
        if (fs.existsSync(manifestPath) && fs.statSync(manifestPath).isFile()) {
          const data = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
          return { projectRoot: dir, manifestPath, data };
        }
      } catch {
        return { projectRoot: dir, manifestPath, data: null };
      }
    }
    const parent = path.dirname(dir);
    if (parent === dir) break;
    dir = parent;
  }
  return null;
}

export function resolveCodexRoles(manifestData) {
  const codexRoles = manifestData?.roles?.codex;
  const orchestrators = normalizeModelList(
    codexRoles?.orchestrator ?? codexRoles?.orchestrators,
    DEFAULT_ORCHESTRATOR_MODELS
  );
  const workers = normalizeModelList(
    codexRoles?.worker ?? codexRoles?.workers,
    DEFAULT_WORKER_MODELS
  );
  return { orchestrators, workers };
}

function modelMatchesAny(activeModel, patterns) {
  if (!activeModel) return false;
  const lower = activeModel.trim().toLowerCase();
  return patterns.some((pat) => lower === pat || lower.includes(pat));
}

function parseFiniteNumber(value) {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.trim()) {
    const parsed = Number(value.trim());
    if (Number.isFinite(parsed)) return parsed;
  }
  return null;
}

function getSessionElapsedMinutes(options, projectRoot) {
  const explicitTtl = parseFiniteNumber(
    options.sessionTtlMinutes ?? process.env.AGENT_HUB_SESSION_TTL_MINUTES
  );
  if (explicitTtl !== null && explicitTtl >= 0) return explicitTtl;

  let startedRaw = options.sessionStartedAt ?? process.env.AGENT_HUB_SESSION_STARTED_AT;
  if (!startedRaw && projectRoot) {
    try {
      const statePath = path.join(projectRoot, ".agent-hub", "state.json");
      if (fs.existsSync(statePath)) {
        const state = JSON.parse(fs.readFileSync(statePath, "utf8"));
        startedRaw = state.session_started_at ?? state.started_at;
      }
    } catch {
      // Ignore unreadable state.json.
    }
  }
  if (!startedRaw) return 0;

  let startedMs = null;
  const asNum = parseFiniteNumber(startedRaw);
  if (asNum !== null) {
    startedMs = asNum > 1e12 ? asNum : asNum * 1000;
  } else if (typeof startedRaw === "string") {
    const parsed = Date.parse(startedRaw);
    if (!Number.isNaN(parsed)) startedMs = parsed;
  }
  if (startedMs === null) return 0;
  return Math.max(0, (Date.now() - startedMs) / 60000);
}

function splitRawSegments(command) {
  const segments = [];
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
    if ((ch === "&" && next === "&") || (ch === "|" && next === "|")) {
      const trimmed = current.trim();
      if (trimmed) segments.push(trimmed);
      current = "";
      i++;
      continue;
    }
    if (
      ch === ";" ||
      ch === "|" ||
      ch === "\r" ||
      ch === "\n" ||
      ch === "(" ||
      ch === ")" ||
      ch === "{" ||
      ch === "}"
    ) {
      const trimmed = current.trim();
      if (trimmed) segments.push(trimmed);
      current = "";
      continue;
    }
    current += ch;
  }
  const trimmed = current.trim();
  if (trimmed) segments.push(trimmed);
  return segments;
}

function normalizeSegmentForLock(rawSeg) {
  const trimmed = rawSeg.trim().replace(/^(?:&|\.|do|then|else)\s+/i, "").trim();
  if (!trimmed) return "";
  if (trimmed[0] === "'" || trimmed[0] === '"') {
    const quote = trimmed[0];
    let closeIdx = -1;
    for (let i = 1; i < trimmed.length; i++) {
      const ch = trimmed[i];
      const prev = trimmed[i - 1];
      if (ch === quote && prev !== "`" && prev !== "\\") {
        closeIdx = i;
        break;
      }
    }
    if (closeIdx > 0) {
      const inner = trimmed.slice(1, closeIdx);
      const rest = trimmed.slice(closeIdx + 1);
      const base = inner.split(/[\\/]/).filter(Boolean).pop() || inner;
      return `${base}${stripQuotedLiterals(rest)}`;
    }
  }
  return stripQuotedLiterals(trimmed);
}

function isHeavyOrEditCommand(command) {
  if (!command || !command.trim()) return false;
  const rawSegments = splitRawSegments(command);
  for (const rawSeg of rawSegments) {
    const seg = normalizeSegmentForLock(rawSeg);
    if (HEAVY_TEST_CMD_RE.test(seg) || DIRECT_EDIT_CMD_RE.test(seg)) {
      return true;
    }
  }
  const stripped = stripQuotedLiterals(command);
  return REDIRECT_WRITE_RE.test(stripped);
}

/**
 * Evaluates marathon quota guard limits against session tokens / TTL.
 */
export function evaluateMarathonQuota(command, options = {}, manifestInfo = null) {
  if (isRecoveryCommand(command)) {
    return { blocked: false };
  }

  const tierRaw = String(options.tier || manifestInfo?.data?.tier || "medium").toLowerCase();
  const threshold = QUOTA_THRESHOLDS[tierRaw] ?? QUOTA_THRESHOLDS.medium;
  const tokens = parseFiniteNumber(options.sessionTokens ?? process.env.AGENT_HUB_SESSION_TOKENS);
  if (tokens === null || tokens <= 0) {
    return { blocked: false };
  }

  const elapsedMinutes = getSessionElapsedMinutes(options, manifestInfo?.projectRoot);

  if (tokens > threshold) {
    return {
      blocked: true,
      rule: "marathon-quota-guard",
      reason: `Blocked by marathon-quota-guard: session tokens (${tokens}) exceeded tier '${tierRaw}' limit (${threshold}). Run \`hub handoff\` before continuing.`,
    };
  }

  if (command && OMO_LOOP_RE.test(command)) {
    const overTtl = elapsedMinutes > MARATHON_TTL_MINUTES;
    if (overTtl) {
      return {
        blocked: true,
        rule: "marathon-quota-guard",
        reason: `Blocked by marathon-quota-guard: omo infinite-loop command exceeded limit (tokens=${tokens}/${threshold}, ttl=${Math.round(elapsedMinutes)}m/${MARATHON_TTL_MINUTES}m). Run \`hub handoff\`.`,
      };
    }
  }

  return { blocked: false };
}

/**
 * Evaluates orchestrator lock for both direct edit tools and heavy shell commands.
 */
export function evaluateOrchestratorLock({ toolName = "", command = "", model = "" } = {}, manifestInfo = null) {
  const activeModel = (
    model ||
    process.env.AGENT_HUB_ACTIVE_MODEL ||
    process.env.CODEX_MODEL ||
    ""
  ).trim();
  if (!activeModel) return { blocked: false };

  const { orchestrators, workers } = resolveCodexRoles(manifestInfo?.data);
  const isWorker = modelMatchesAny(activeModel, workers);
  const isOrchestrator = modelMatchesAny(activeModel, orchestrators);

  if (!isOrchestrator || isWorker) {
    return { blocked: false };
  }

  const normalizedTool = String(toolName || "").trim().toLowerCase();
  if (normalizedTool && EDIT_TOOLS.has(normalizedTool)) {
    return {
      blocked: true,
      rule: "orchestrator-lock",
      reason: `Blocked by orchestrator-lock: active model '${activeModel}' cannot call direct edit tool '${toolName}'. Delegate to lazycodex-worker-medium (gpt-6-luna) with fork_turns="none" (fork_context: false).`,
    };
  }

  if (isHeavyOrEditCommand(command)) {
    return {
      blocked: true,
      rule: "orchestrator-lock",
      reason: `Blocked by orchestrator-lock: active model '${activeModel}' cannot run heavy test/edit shell commands directly. Delegate to lazycodex-worker-medium (gpt-6-luna) with fork_turns="none" (fork_context: false).`,
    };
  }

  return { blocked: false };
}

/**
 * Full PreToolUse evaluator handling edit tools, orchestrator lock, marathon quota guard,
 * and existing shell token-guard rules.
 */
export function evaluateToolCall({
  toolName = "",
  command = "",
  model = "",
  cwd,
  sessionTokens,
  sessionStartedAt,
  sessionTtlMinutes,
  tier,
} = {}) {
  const effectiveCwd = cwd || process.cwd();
  const manifestInfo = findProjectManifest(effectiveCwd);
  const unwrappedCommand =
    typeof command === "string" && command.trim() ? unwrapShellCommand(command) : command;

  const selfModDecision = evaluateSelfModificationLock(command);
  if (selfModDecision.blocked) return selfModDecision;

  const quotaDecision = evaluateMarathonQuota(
    unwrappedCommand,
    { sessionTokens, sessionStartedAt, sessionTtlMinutes, tier },
    manifestInfo
  );
  if (quotaDecision.blocked) return quotaDecision;

  const lockDecision = evaluateOrchestratorLock(
    { toolName, command: unwrappedCommand, model },
    manifestInfo
  );
  if (lockDecision.blocked) return lockDecision;

  if (typeof command === "string" && command.trim()) {
    return evaluateShellCommand(unwrappedCommand, {
      cwd: effectiveCwd,
      skipPolicyChecks: true,
    });
  }

  return { blocked: false };
}

/**
 * Evaluates a shell command string against token-guard blocking rules.
 * @param {string} command
 * @param {{ cwd?: string, model?: string, sessionTokens?: number|string, sessionStartedAt?: number|string, sessionTtlMinutes?: number|string, tier?: string, skipPolicyChecks?: boolean }} [options]
 * @returns {{ blocked: boolean, rule?: string, reason?: string }}
 */
export function evaluateShellCommand(command, options = {}) {
  if (typeof command !== "string" || !command.trim()) {
    return { blocked: false };
  }

  const cwd = options.cwd || process.cwd();
  const effectiveCommand = unwrapShellCommand(command);

  if (!options.skipPolicyChecks) {
    const selfModDecision = evaluateSelfModificationLock(command);
    if (selfModDecision.blocked) return selfModDecision;

    const manifestInfo = findProjectManifest(cwd);
    const quotaDecision = evaluateMarathonQuota(effectiveCommand, options, manifestInfo);
    if (quotaDecision.blocked) return quotaDecision;

    const lockDecision = evaluateOrchestratorLock(
      { toolName: options.toolName || "", command: effectiveCommand, model: options.model || "" },
      manifestInfo
    );
    if (lockDecision.blocked) return lockDecision;
  }

  // Rule 1: Block reads/references into .codex\plugins\cache
  if (PLUGIN_CACHE_RE.test(effectiveCommand)) {
    return {
      blocked: true,
      rule: "codex-plugin-cache",
      reason:
        "Blocked access to .codex\\plugins\\cache. Do not read cached plugin bundles directly.",
    };
  }

  const stripped = stripQuotedLiterals(effectiveCommand);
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
  const statements = splitStatements(effectiveCommand);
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
