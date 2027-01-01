// Shared shell command guard rules for Codex (PreToolUse) and OpenCode (execute.before).
// Pure ESM module using only Node.js built-ins (zero external dependencies).

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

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
export const CONTEXT_PROFILES = {
  economy: 64000,
  balanced: 120000,
  extended: 240000,
  long_context: 240000,
};
export const HARD_QUOTA_LIMIT = 100000;
export const MARATHON_TTL_MINUTES = 45;
const ROLLOUT_HEAD_BYTES = 16 * 1024;
const ROLLOUT_TAIL_BYTES = 64 * 1024;
const ROLLOUT_TAIL_RETRY_BYTES = 4 * 1024 * 1024;
const ROLLOUT_MAX_SCAN_FILES = 40;
const UNITY_YAML_MAX_BYTES = 4 * 1024;
const STATE_MD_PATH_RE =
  /(?:^|[\s"'`=/\\])(?:\.agent-hub[\\/]STATE\.md|(?:\.agent-hub[\\/])?HANDOFF\.md)(?=$|[\s"'`);,|&])/i;
const QUOTA_RECOVERY_TOOL_RE =
  /^(?:.*[:._/])?(?:send_message|read_file|hub_raw|hub_project)$/i;

export const MODEL_TIER_QUOTAS = {
  heavy: { soft: 65000, hard: 120000 },
  medium: { soft: 120000, hard: 220000 },
  worker: { soft: 150000, hard: null },
};
const WORKER_TIER_MODEL_RE =
  /(?:^|[-_/.:\s])(?:luna|flash|helium|hydrogen|haiku|nano|spark|mini|low|worker)(?:$|[-_/.:\s0-9])/i;
const HEAVY_TIER_MODEL_RE =
  /(?:^|[-_/.:\s])(?:astra|sol|terra|opus|heavy|xhigh|high|max|carbon|neon)(?:$|[-_/.:\s0-9])/i;
const MEDIUM_TIER_MODEL_RE =
  /(?:^|[-_/.:\s])(?:medium|sonnet)(?:$|[-_/.:\s0-9])/i;

export const EDIT_TOOLS = new Set([
  "apply_patch",
  "write_file",
  "edit_file",
  "replace_file_content",
  "multi_replace_file_content",
  "create_file",
]);

export const READ_ONLY_TOOLS = new Set([
  "read_file",
  "view_file",
  "view_file_outline",
  "view_code_item",
]);

const ORCHESTRATOR_IMAGE_EXTS = new Set([
  ".png",
  ".jpg",
  ".jpeg",
  ".webp",
  ".gif",
  ".heic",
  ".heif",
  ".bmp",
  ".ico",
]);
const ORCHESTRATOR_MD_EXTS = new Set([".md", ".markdown"]);
const ORCHESTRATOR_DENIED_READ_EXTS = new Set([
  ".pdf",
  ".txt",
  ".log",
  ".jsonl",
  ".ndjson",
  ".csv",
  ".tsv",
  ".xml",
  ".sql",
  ".har",
  ".dump",
  ".out",
]);
const ORCHESTRATOR_STRUCTURED_DATA_EXTS = new Set([".json", ".yaml", ".yml"]);
export const ORCHESTRATOR_MD_MAX_BYTES = 48 * 1024;
export const ORCHESTRATOR_MD_MAX_LINES = 1000;
export const ORCHESTRATOR_STRUCTURED_MAX_BYTES = 24 * 1024;
const ORCHESTRATOR_MD_SAMPLE_BYTES = 12 * 1024;
const ORCHESTRATOR_MD_LOG_NAME_RE =
  /(?:^|[._-])(?:log|logs|transcript|dump|stdout|stderr)\.(?:md|markdown)$/i;
const ORCHESTRATOR_MD_LOG_LINE_RE =
  /^(?:\s*\[?\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}|\s*\d{2}:\d{2}:\d{2}[.,]\d{3}|\s*(?:\[(?:INFO|WARN|WARNING|ERROR|DEBUG|TRACE|FATAL|CRITICAL)\]|(?:INFO|WARN|WARNING|ERROR|DEBUG|TRACE|FATAL|CRITICAL)\s*[:|\-\]])|\s*\{[^\r\n]*"(?:ts|timestamp|level|msg|message|event|logger|tool|decision)"\s*:|\s*(?:Traceback \(most recent call last\):|File ".*", line \d+|at\s+\S+\s+\([^)]+:\d+:\d+\)|FAILED\s+\S+::))/i;
const ORCHESTRATOR_CORE_MD_RE =
  /(?:^|[\\/])(?:\.agent-hub[\\/](?:STATE|arch|lessons)\.md|HANDOFF\.md)$/i;

const HEAVY_TEST_CMD_RE =
  /\b(?:pytest|py\.test|python(?:3)?(?:\.exe)?\s+-m\s+pytest|npm(?:\.cmd|\.exe)?\s+(?:run\s+)?test|pnpm(?:\.cmd|\.exe)?\s+(?:run\s+)?test|yarn(?:\.cmd|\.exe)?\s+test|npx(?:\.cmd|\.exe)?\s+(?:vitest|jest|playwright)|cargo(?:\.exe)?\s+test|go(?:\.exe)?\s+test|dotnet(?:\.exe)?\s+test|mvn(?:\.cmd|\.bat)?\s+test|gradle(?:\.bat)?\s+test|unity(?:\.exe)?\s+[^\r\n]*-batchmode)\b/i;
const NOISY_TEST_NUDGE_RE =
  /\b(?:cargo(?:\.exe)?\s+test|pytest|py\.test|python(?:3)?(?:\.exe)?\s+-m\s+(?:pytest|unittest)|unittest|npm(?:\.cmd|\.exe)?\s+(?:run\s+)?test)\b/i;
const SUBAGENT_REUSE_LIMIT = 2;
const SUBAGENT_STATE_TTL_MS = 2 * 60 * 60 * 1000;
const SUBAGENT_STATE_MAX_KEYS = 20;
const SUBAGENT_STATE_MAX_RECIPIENTS = 50;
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
const UNITY_COPY_CMD_RE = /^(?:copy-item|cpi|cp|copy|robocopy|xcopy)(?=\s|$)/i;
const UNITY_LIBRARY_CACHE_RE = /(?:Library[\\/](?:DataStore|PackageCache|PlayerDataCache|ArtifactDB|SourceAssetDB)|UDSData_)/i;
const UNITY_PROC_RE = /\b(?:Unity|UnityShaderCompiler)\b/i;
const UNITY_PROC_QUERY_RE = /\b(?:Get-Process|Get-CimInstance|Get-WmiObject|tasklist|pgrep|ps)\b/i;
const UNITY_LOOP_OR_TAIL_RE = /\b(?:while|for|foreach|until)\b|(?:^|\s)-(?:wait|tail)\b|\btail\s+-f\b/i;
const UNITY_POLL_LOG_RE = /\b(?:while|for|foreach|until)\b|(?:^|\s)-wait\b|\btail\s+-f\b/i;
const UNITY_SLEEP_RE = /\b(?:Start-Sleep|sleep|timeout(?:\.exe)?\s+\/t)\b/i;
const UNITY_LOG_TAIL_RE = /\b(?:Editor\.log|Unity[^\\/\s]*\.log)\b/i;
const UNITY_YAML_EXT_RE = /\.(?:unity|prefab|asset|mat|meta)$/i;
const B64_ENCODE_RE = /\b(?:b64encode|ToBase64String)\b/i;
const B64_MEDIA_HINT_RE = /\b(?:image|audio|png|jpe?g|webp|wav|mp3|ogg|flac)\b|data:(?:image|audio)\//i;
const B64_FILE_WRITE_HINT_RE = /\b(?:WriteAllText|WriteAllBytes|write_text|write_bytes|writeFileSync|Set-Content|Out-File)\b|\.write\s*\(|open\s*\([^)]*['"][wa]|\.omo[\\/]tmp\b/i;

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

function isFileLargerThan(target, cwd, maxBytes) {
  if (!target || /[*?]/.test(target)) return false;
  try {
    const resolved = path.isAbsolute(target) ? target : path.resolve(cwd || process.cwd(), target);
    const stat = fs.statSync(resolved);
    return stat.isFile() && stat.size > maxBytes;
  } catch {
    return false;
  }
}

/**
 * Returns true if the given path points to an existing regular file > READ_MAX_BYTES.
 */
function isLargeFile(target, cwd) {
  return isFileLargerThan(target, cwd, READ_MAX_BYTES);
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

const INIT_TIER_IGNORE_DIRS = new Set([
  ".git",
  "node_modules",
  ".venv",
  "venv",
  "dist",
  "build",
  "__pycache__",
  "Library",
  "Temp",
  "Obj",
  "target",
  ".next",
  ".cache",
  "out",
]);

export function normalizePathForMatch(targetPath) {
  if (typeof targetPath !== "string" || !targetPath.trim()) return "";
  let resolved = path.resolve(targetPath.trim());
  const root = path.parse(resolved).root;
  while (resolved.length > root.length && (resolved.endsWith("/") || resolved.endsWith("\\"))) {
    resolved = resolved.slice(0, -1);
  }
  return process.platform === "win32" ? resolved.toLowerCase() : resolved;
}

export function readGlobalConfig() {
  const defaults = {
    install_mode: "global_prompt",
    prompt_uninitialized: true,
    default_scope: "local_only",
    ignored_projects: [],
  };
  const hubHome = process.env.AGENT_HUB_HOME || path.join(os.homedir(), ".agent-hub");
  const configPath = path.join(hubHome, "global.json");
  try {
    if (!fs.existsSync(configPath)) return defaults;
    const raw = JSON.parse(fs.readFileSync(configPath, "utf8"));
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return defaults;
    return {
      install_mode:
        typeof raw.install_mode === "string" && raw.install_mode.trim()
          ? raw.install_mode.trim().toLowerCase()
          : defaults.install_mode,
      prompt_uninitialized:
        typeof raw.prompt_uninitialized === "boolean"
          ? raw.prompt_uninitialized
          : defaults.prompt_uninitialized,
      default_scope:
        typeof raw.default_scope === "string" && raw.default_scope.trim()
          ? raw.default_scope.trim().toLowerCase()
          : defaults.default_scope,
      ignored_projects: Array.isArray(raw.ignored_projects)
        ? raw.ignored_projects.filter((item) => typeof item === "string" && item.trim())
        : defaults.ignored_projects,
    };
  } catch {
    return defaults;
  }
}

export function isIgnoredProject(dirPath, globalConfig) {
  const ignored = globalConfig?.ignored_projects;
  if (!Array.isArray(ignored) || ignored.length === 0) return false;
  const normDir = normalizePathForMatch(dirPath);
  if (!normDir) return false;
  const sep = process.platform === "win32" ? "\\" : "/";
  for (const entry of ignored) {
    const normEntry = normalizePathForMatch(entry);
    if (!normEntry) continue;
    if (normDir === normEntry || normDir.startsWith(normEntry + sep)) {
      return true;
    }
  }
  return false;
}

export function isExcludedRootDir(dirPath) {
  const normTarget = normalizePathForMatch(dirPath);
  if (!normTarget) return true;
  const home = os.homedir();
  const excluded = [
    home,
    path.join(home, "Desktop"),
    path.join(home, "Downloads"),
    path.join(home, "Documents"),
    os.tmpdir(),
  ];
  if (process.env.TEMP) excluded.push(process.env.TEMP);
  if (process.env.TMP) excluded.push(process.env.TMP);
  for (const ex of excluded) {
    if (ex && normTarget === normalizePathForMatch(ex)) {
      return true;
    }
  }
  return false;
}

export function estimateProjectTierAndPreset(dirPath) {
  const root = path.resolve(dirPath || process.cwd());
  try {
    const assetsDir = path.join(root, "Assets");
    if (fs.existsSync(assetsDir) && fs.statSync(assetsDir).isDirectory()) {
      return { tier: "large", preset: "performance" };
    }
  } catch {
    // Ignore unreadable Assets directory.
  }

  let fileCount = 0;
  const stack = [{ dir: root, depth: 0 }];
  while (stack.length > 0) {
    const { dir, depth } = stack.pop();
    let entries;
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true });
    } catch {
      continue;
    }
    for (const entry of entries) {
      if (entry.isDirectory()) {
        if (depth < 3 && !INIT_TIER_IGNORE_DIRS.has(entry.name)) {
          stack.push({ dir: path.join(dir, entry.name), depth: depth + 1 });
        }
      } else if (entry.isFile()) {
        fileCount += 1;
        if (fileCount > 150) {
          return { tier: "large", preset: "performance" };
        }
      }
    }
  }
  if (fileCount <= 30) return { tier: "small", preset: "economy" };
  return { tier: "medium", preset: "balanced" };
}

function isRecoveryCommand(command) {
  if (typeof command !== "string" || !command.trim()) return false;
  const stripped = stripQuotedLiterals(command);
  const segments = splitSegments(stripped);
  if (segments.length === 0) return false;
  return segments.every((seg) => RECOVERY_CMD_RE.test(seg));
}

function resolveMainRepoFromGitFile(dir) {
  const dotGit = path.join(dir, ".git");
  try {
    if (!fs.existsSync(dotGit) || !fs.statSync(dotGit).isFile()) return null;
    const raw = fs.readFileSync(dotGit, "utf8");
    const match = raw.match(/^\s*gitdir:\s*(.+?)\s*$/im);
    if (!match) return null;
    const gitdirRaw = match[1].trim();
    if (!gitdirRaw) return null;
    const gitdir = path.isAbsolute(gitdirRaw)
      ? path.resolve(gitdirRaw)
      : path.resolve(dir, gitdirRaw);
    const normalized = gitdir.replace(/\\/g, "/").replace(/\/+$/, "");
    const wtIdx = normalized.lastIndexOf("/worktrees/");
    if (wtIdx > 0) {
      const commonGitDir = normalized.slice(0, wtIdx);
      const mainRoot = path.dirname(commonGitDir);
      if (mainRoot && mainRoot !== commonGitDir) {
        return path.resolve(mainRoot);
      }
    }
    const commondirFile = path.join(gitdir, "commondir");
    if (fs.existsSync(commondirFile) && fs.statSync(commondirFile).isFile()) {
      const rel = fs.readFileSync(commondirFile, "utf8").trim();
      if (rel) {
        const commonGitDir = path.isAbsolute(rel)
          ? path.resolve(rel)
          : path.resolve(gitdir, rel);
        const mainRoot = path.dirname(commonGitDir);
        if (mainRoot && mainRoot !== commonGitDir) {
          return path.resolve(mainRoot);
        }
      }
    }
  } catch {
    return null;
  }
  return null;
}

/**
 * Walks up from cwd looking for `.agent-hub/manifest.json`, skipping os.homedir().
 * If a directory has a `.git` file pointing to a worktree gitdir, falls back to the main repo manifest.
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

      const mainRepoRoot = resolveMainRepoFromGitFile(dir);
      if (mainRepoRoot && !isHomeDir(mainRepoRoot)) {
        const mainManifestPath = path.join(mainRepoRoot, ".agent-hub", "manifest.json");
        try {
          if (fs.existsSync(mainManifestPath) && fs.statSync(mainManifestPath).isFile()) {
            const data = JSON.parse(fs.readFileSync(mainManifestPath, "utf8"));
            return { projectRoot: mainRepoRoot, manifestPath: mainManifestPath, data };
          }
        } catch {
          return { projectRoot: mainRepoRoot, manifestPath: mainManifestPath, data: null };
        }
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
  const workers = normalizeModelList(
    codexRoles?.worker ?? codexRoles?.workers,
    DEFAULT_WORKER_MODELS
  );
  const baseOrchestrators = normalizeModelList(
    codexRoles?.orchestrators ?? codexRoles?.orchestrator,
    DEFAULT_ORCHESTRATOR_MODELS
  );
  const experts = normalizeModelList(
    codexRoles?.experts ?? codexRoles?.expert,
    []
  );
  const orchestrators = [...new Set([...baseOrchestrators, ...experts])].filter(
    (m) => !workers.includes(m)
  );
  return { orchestrators, experts, workers };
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

function normalizeFsPath(p) {
  if (!p || typeof p !== "string") return "";
  const resolved = path.resolve(p).replace(/[\\/]+$/, "");
  return process.platform === "win32" ? resolved.toLowerCase() : resolved;
}

function isStateMdHandoff(command, toolName = "", targetPath = "") {
  const normalizedTool = String(toolName || "").trim().toLowerCase();
  if (normalizedTool && EDIT_TOOLS.has(normalizedTool) && targetPath) {
    const norm = String(targetPath).replace(/\//g, "\\").toLowerCase();
    if (
      norm.endsWith("\\.agent-hub\\state.md") ||
      norm === ".agent-hub\\state.md" ||
      norm.endsWith("\\handoff.md") ||
      norm === "handoff.md"
    ) {
      return true;
    }
  }
  if (command && STATE_MD_PATH_RE.test(command)) {
    return true;
  }
  return false;
}

export function classifyModelTier(model = "", manifestInfo = null) {
  const trimmed = String(model || "").trim();
  if (!trimmed) return "unknown";
  const { orchestrators, workers } = resolveCodexRoles(manifestInfo?.data);
  if (WORKER_TIER_MODEL_RE.test(trimmed) || modelMatchesAny(trimmed, workers)) {
    return "worker";
  }
  if (HEAVY_TIER_MODEL_RE.test(trimmed) || modelMatchesAny(trimmed, orchestrators)) {
    return "heavy";
  }
  if (MEDIUM_TIER_MODEL_RE.test(trimmed)) {
    return "medium";
  }
  return "unknown";
}

export function resolveQuotaLimits(options = {}, manifestInfo = null) {
  const tierRaw = String(options.tier || manifestInfo?.data?.tier || "medium").toLowerCase();
  const activeModel = String(
    options.model ||
      process.env.AGENT_HUB_ACTIVE_MODEL ||
      process.env.CODEX_MODEL ||
      ""
  ).trim();
  const modelTier = classifyModelTier(activeModel, manifestInfo);
  const presetRaw = String(manifestInfo?.data?.preset || "").trim().toLowerCase();
  const isLongContext = presetRaw === "long_context";

  let baseSoft;
  let baseHard;
  if (modelTier === "heavy") {
    baseSoft = MODEL_TIER_QUOTAS.heavy.soft;
    baseHard = MODEL_TIER_QUOTAS.heavy.hard;
  } else if (modelTier === "medium") {
    baseSoft = MODEL_TIER_QUOTAS.medium.soft;
    baseHard = MODEL_TIER_QUOTAS.medium.hard;
  } else if (modelTier === "worker") {
    baseSoft = MODEL_TIER_QUOTAS.worker.soft;
    baseHard = null;
  } else {
    baseSoft = QUOTA_THRESHOLDS[tierRaw] ?? QUOTA_THRESHOLDS.medium;
    baseHard = HARD_QUOTA_LIMIT;
  }

  if (isLongContext) {
    baseSoft = Math.round(baseSoft * 2);
    if (baseHard !== null) {
      baseHard = Math.round(baseHard * 2);
    }
  }

  const softOverride = parseFiniteNumber(
    options.softQuotaTokens ??
      process.env.AGENT_HUB_SOFT_QUOTA_TOKENS ??
      manifestInfo?.data?.quota_soft_limit ??
      manifestInfo?.data?.quota?.soft_tokens ??
      manifestInfo?.data?.soft_quota_tokens
  );
  const envHardOverride = parseFiniteNumber(
    options.hardQuotaTokens ?? process.env.AGENT_HUB_HARD_QUOTA_TOKENS
  );
  const manifestHardOverride = parseFiniteNumber(
    manifestInfo?.data?.quota_hard_limit ??
      manifestInfo?.data?.quota?.hard_tokens ??
      manifestInfo?.data?.hard_quota_tokens
  );

  const softThreshold =
    softOverride !== null && softOverride > 0 ? softOverride : baseSoft;

  let hardThreshold = baseHard;
  if (envHardOverride !== null && envHardOverride > 0) {
    hardThreshold = envHardOverride;
  } else if (modelTier === "worker") {
    hardThreshold = null;
  } else if (manifestHardOverride !== null && manifestHardOverride > 0) {
    hardThreshold = manifestHardOverride;
  }

  return {
    tierRaw,
    modelTier,
    activeModel,
    isLongContext,
    softThreshold,
    hardThreshold,
  };
}

function listRecentRolloutFiles(sessionsDir, maxFiles = ROLLOUT_MAX_SCAN_FILES) {
  const files = [];
  const stack = [sessionsDir];
  while (stack.length > 0) {
    const dir = stack.pop();
    let entries;
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true });
    } catch {
      continue;
    }
    for (const entry of entries) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        stack.push(full);
      } else if (entry.isFile() && entry.name.endsWith(".jsonl")) {
        try {
          const st = fs.statSync(full);
          files.push({ file: full, name: entry.name, size: st.size, mtimeMs: st.mtimeMs });
        } catch {
          // Skip unreadable file.
        }
      }
    }
  }
  files.sort((a, b) => b.mtimeMs - a.mtimeMs);
  return files.slice(0, maxFiles);
}

function readRolloutHeadMeta(filePath, fileSize) {
  let fd;
  try {
    fd = fs.openSync(filePath, "r");
    const readSize = Math.min(fileSize, ROLLOUT_HEAD_BYTES);
    const buf = Buffer.alloc(readSize);
    fs.readSync(fd, buf, 0, readSize, 0);
    const text = buf.toString("utf8");
    const lines = text.split(/\r?\n/);
    for (const line of lines) {
      if (!line.trim()) continue;
      try {
        const rec = JSON.parse(line);
        if (rec && rec.type === "session_meta" && rec.payload && typeof rec.payload === "object") {
          const p = rec.payload;
          const src = p.source;
          const isSubagent = Boolean(
            p.parent_thread_id ||
              p.forked_from_id ||
              (src && typeof src === "object" && Object.prototype.hasOwnProperty.call(src, "subagent")) ||
              (typeof src === "string" && src.toLowerCase().includes("subagent"))
          );
          return {
            sessionId: p.session_id || p.id || null,
            id: p.id || null,
            parentThreadId: p.parent_thread_id || p.forked_from_id || null,
            isSubagent,
            cwd: p.cwd || "",
          };
        }
      } catch {
        // Skip truncated/invalid head line.
      }
    }
  } catch {
    // Ignore unreadable rollout file.
  } finally {
    if (fd !== undefined) {
      try {
        fs.closeSync(fd);
      } catch {
        // ignore
      }
    }
  }
  return null;
}

function parseTimestampMs(raw) {
  const asNum = parseFiniteNumber(raw);
  if (asNum !== null && asNum > 0) {
    return asNum > 1e12 ? asNum : asNum * 1000;
  }
  if (typeof raw === "string" && raw.trim()) {
    const parsed = Date.parse(raw.trim());
    if (!Number.isNaN(parsed) && parsed > 0) return parsed;
  }
  return null;
}

function scanRolloutTailSlice(fd, fileSize, maxTailBytes) {
  const readSize = Math.min(fileSize, maxTailBytes);
  const offset = Math.max(0, fileSize - readSize);
  const buf = Buffer.alloc(readSize);
  fs.readSync(fd, buf, 0, readSize, offset);
  const lines = buf.toString("utf8").split(/\r?\n/);
  if (offset > 0 && lines.length > 0) lines.shift();
  let sessionTokens = null;
  let model = "";
  let lastEventTsMs = null;
  for (let i = lines.length - 1; i >= 0; i--) {
    const line = lines[i];
    if (!line.trim()) continue;
    let rec;
    try {
      rec = JSON.parse(line);
    } catch {
      continue;
    }
    if (!rec || typeof rec !== "object") continue;
    const p = rec.payload && typeof rec.payload === "object" ? rec.payload : null;
    if (lastEventTsMs === null) {
      const tsCandidate =
        rec.timestamp ??
        rec.ts ??
        rec.created_at ??
        (p && (p.timestamp ?? p.ts ?? p.created_at));
      const parsedTs = parseTimestampMs(tsCandidate);
      if (parsedTs !== null) {
        lastEventTsMs = parsedTs;
      }
    }
    if (sessionTokens === null && p && p.type === "token_count") {
      const inputTok = p.info && p.info.last_token_usage
        ? parseFiniteNumber(p.info.last_token_usage.input_tokens)
        : null;
      if (inputTok !== null && inputTok > 0) {
        sessionTokens = inputTok;
      }
    }
    if (!model) {
      const m = rec.model || (p && (p.model || p.model_name));
      if (typeof m === "string" && m.trim()) {
        model = m.trim();
      }
    }
    if (sessionTokens !== null && model && lastEventTsMs !== null) break;
  }
  return { sessionTokens, model, lastEventTsMs };
}

function readRolloutTailUsage(filePath, fileSize) {
  let fd;
  try {
    fd = fs.openSync(filePath, "r");
    const first = scanRolloutTailSlice(fd, fileSize, ROLLOUT_TAIL_BYTES);
    if ((first.sessionTokens === null || first.lastEventTsMs === null) && fileSize > ROLLOUT_TAIL_BYTES) {
      const retry = scanRolloutTailSlice(fd, fileSize, ROLLOUT_TAIL_RETRY_BYTES);
      return {
        sessionTokens: retry.sessionTokens ?? first.sessionTokens,
        model: retry.model || first.model,
        lastEventTsMs: first.lastEventTsMs ?? retry.lastEventTsMs,
      };
    }
    return first;
  } catch {
    return { sessionTokens: null, model: "", lastEventTsMs: null };
  } finally {
    if (fd !== undefined) {
      try {
        fs.closeSync(fd);
      } catch {
        // ignore
      }
    }
  }
}

/**
 * Resolves the active Codex sessions directory with multi-profile auto-discovery:
 * 1) CODEX_SESSIONS_DIR
 * 2) CODEX_HOME/sessions
 * 3) Hook-relative ../sessions (if directory exists, e.g. .codex-plus2/hooks -> .codex-plus2/sessions)
 * 4) ~/.codex/sessions
 */
export function resolveCodexSessionsDir() {
  const envSessions = (process.env.CODEX_SESSIONS_DIR || "").trim();
  if (envSessions) {
    return path.resolve(envSessions);
  }
  const envHome = (process.env.CODEX_HOME || "").trim();
  if (envHome) {
    return path.join(path.resolve(envHome), "sessions");
  }
  try {
    const hookDir = path.dirname(fileURLToPath(import.meta.url));
    const hookRelative = path.resolve(hookDir, "..", "sessions");
    if (fs.existsSync(hookRelative) && fs.statSync(hookRelative).isDirectory()) {
      return hookRelative;
    }
  } catch {
    // Ignore filesystem errors during hook-relative discovery.
  }
  return path.join(os.homedir(), ".codex", "sessions");
}

/**
 * Reads latest last_token_usage.input_tokens (and model if present) from the active
 * Codex rollout JSONL using a fast head+tail read.
 */
export function readCodexRolloutMeta({ cwd = "", sessionId = "", threadId = "", transcriptPath = "" } = {}) {
  const empty = {
    sessionTokens: null,
    model: "",
    sessionId: null,
    isSubagent: false,
    rolloutPath: null,
    lastEventTsMs: null,
  };

  const directPath = typeof transcriptPath === "string" ? transcriptPath.trim() : "";
  if (directPath) {
    try {
      if (fs.existsSync(directPath)) {
        const st = fs.statSync(directPath);
        if (st.size > 0) {
          const head = readRolloutHeadMeta(directPath, st.size);
          const usage = readRolloutTailUsage(directPath, st.size);
          return {
            sessionTokens: usage.sessionTokens,
            model: usage.model,
            sessionId: head?.id || head?.sessionId || sessionId || null,
            isSubagent: Boolean(head?.isSubagent),
            rolloutPath: directPath,
            lastEventTsMs: usage.lastEventTsMs ?? null,
          };
        }
      }
    } catch {
      // Fall back to sessions directory scan.
    }
  }

  const sessionsDir = resolveCodexSessionsDir();
  try {
    if (!fs.existsSync(sessionsDir)) return empty;
  } catch {
    return empty;
  }

  const targetThread = typeof threadId === "string" ? threadId.trim() : "";
  const targetSession = typeof sessionId === "string" ? sessionId.trim() : "";
  const lookupId = targetThread || targetSession;
  const targetCwd = cwd ? normalizeFsPath(cwd) : "";
  const candidates = listRecentRolloutFiles(sessionsDir, ROLLOUT_MAX_SCAN_FILES);

  let matched = null;
  let matchedMeta = null;
  let sessionFallback = null;
  let sessionFallbackMeta = null;
  for (const item of candidates) {
    if (item.size <= 0) continue;
    const head = readRolloutHeadMeta(item.file, item.size);
    if (lookupId) {
      if ((head && head.id === lookupId) || item.name.includes(lookupId)) {
        matched = item;
        matchedMeta = head;
        break;
      }
      if (!sessionFallback && head && head.sessionId === lookupId) {
        sessionFallback = item;
        sessionFallbackMeta = head;
      }
      continue;
    }
    if (targetCwd && head && head.cwd && normalizeFsPath(head.cwd) === targetCwd) {
      matched = item;
      matchedMeta = head;
      break;
    }
  }

  if (!matched && sessionFallback) {
    matched = sessionFallback;
    matchedMeta = sessionFallbackMeta;
  }

  if (!matched) return empty;
  const usage = readRolloutTailUsage(matched.file, matched.size);
  return {
    sessionTokens: usage.sessionTokens,
    model: usage.model,
    sessionId: matchedMeta?.id || matchedMeta?.sessionId || lookupId || null,
    isSubagent: Boolean(matchedMeta?.isSubagent),
    rolloutPath: matched.file,
    lastEventTsMs: usage.lastEventTsMs ?? null,
  };
}

/**
 * Evaluates marathon quota guard limits against session tokens / TTL.
 */
export function evaluateMarathonQuota(command, options = {}, manifestInfo = null) {
  const hasExplicitOption =
    Object.prototype.hasOwnProperty.call(options, "sessionTokens") &&
    options.sessionTokens !== undefined;
  const envTokensRaw = process.env.AGENT_HUB_SESSION_TOKENS;
  const hasEnvTokens = typeof envTokensRaw === "string" && envTokensRaw.trim() !== "";

  let tokens = null;
  let rolloutModel = "";
  if (hasExplicitOption) {
    tokens = parseFiniteNumber(options.sessionTokens);
  } else if (hasEnvTokens) {
    tokens = parseFiniteNumber(envTokensRaw);
  } else {
    const rollout = readCodexRolloutMeta({
      cwd: options.cwd || manifestInfo?.projectRoot || "",
      sessionId: options.sessionId || "",
    });
    tokens = rollout.sessionTokens;
    rolloutModel = rollout.model || "";
  }

  if (tokens === null || tokens <= 0) {
    return { blocked: false };
  }

  const effectiveModel = options.model || rolloutModel;
  const { tierRaw, modelTier, softThreshold, hardThreshold } = resolveQuotaLimits(
    { ...options, model: effectiveModel },
    manifestInfo
  );

  const normTool = String(options.toolName || "").trim();
  const recoveryAllowed =
    isRecoveryCommand(command) ||
    isStateMdHandoff(command, normTool, options.targetPath) ||
    QUOTA_RECOVERY_TOOL_RE.test(normTool);
  const elapsedMinutes = getSessionElapsedMinutes(options, manifestInfo?.projectRoot);

  const compactionMode = (
    String(
      options.compactionMode ??
        process.env.AGENT_HUB_COMPACTION_MODE ??
        manifestInfo?.data?.compaction_mode ??
        ""
    )
      .trim()
      .toLowerCase() || "native_first"
  );

  if (compactionMode === "native_first") {
    const profileKey = String(
      options.contextProfile ??
        manifestInfo?.data?.context_profile ??
        manifestInfo?.data?.preset ??
        "balanced"
    )
      .trim()
      .toLowerCase();
    const customTarget = parseFiniteNumber(
      options.autoCompactTokenLimit ??
        manifestInfo?.data?.auto_compact_token_limit ??
        manifestInfo?.data?.context_target_tokens
    );
    const targetTokens =
      customTarget !== null && customTarget > 0
        ? customTarget
        : CONTEXT_PROFILES[profileKey] ?? CONTEXT_PROFILES.balanced;
    const checkpointThreshold = Math.round(targetTokens * 0.85);
    const safetyHard = parseFiniteNumber(
      options.safetyHardLimit ?? manifestInfo?.data?.safety_hard_limit
    );
    if (safetyHard !== null && safetyHard > 0 && tokens >= safetyHard && !recoveryAllowed) {
      if (!manifestInfo) {
        return {
          blocked: false,
          rule: "marathon-quota-guard-warn",
          tokens,
          warning: `WARNING [marathon-quota-guard] (portable warn-only): session tokens (${tokens}/${safetyHard}) in native_first compaction mode.`,
        };
      }
      return {
        blocked: true,
        rule: "marathon-quota-guard",
        tokens,
        reason: `Blocked by safety hard limit (${tokens}/${safetyHard}) in native_first compaction mode. Update .agent-hub/STATE.md and compact or start a new chat.`,
      };
    }
    if (tokens >= checkpointThreshold) {
      return {
        blocked: false,
        rule: "marathon-quota-guard-warn",
        tokens,
        warning: `WARNING [marathon-quota-guard]: session tokens (${tokens}) approaching native auto-compaction target (${targetTokens}, profile '${profileKey}'). Update .agent-hub/STATE.md so durable state survives compaction.`,
      };
    }
    return { blocked: false, tokens };
  }

  if (hardThreshold !== null && tokens >= hardThreshold) {
    if (!manifestInfo) {
      return {
        blocked: false,
        rule: "marathon-quota-guard-warn",
        tokens,
        warning: `WARNING [marathon-quota-guard] (portable warn-only): session tokens (${tokens}) reached threshold (${hardThreshold}, tier '${tierRaw}'/${modelTier}). Wrap up soon or initialize Partispanya.`,
      };
    }
    if (recoveryAllowed) {
      return {
        blocked: false,
        rule: "marathon-quota-guard-handoff",
        tokens,
        warning: `Allowing STATE.md/HANDOFF.md/recovery while session tokens (${tokens}) >= hard limit (${hardThreshold}). Write a 10-line handoff and ask the user to open a new chat.`,
      };
    }
    return {
      blocked: true,
      rule: "marathon-quota-guard",
      tokens,
      reason: `Blocked by marathon-quota-guard: session tokens (${tokens}) reached hard limit (${hardThreshold}, tier '${tierRaw}'/${modelTier} soft=${softThreshold}). Write a 10-line handoff to .agent-hub/STATE.md and ask the user to open a new chat.`,
    };
  }

  if (command && OMO_LOOP_RE.test(command)) {
    const overTtl = elapsedMinutes > MARATHON_TTL_MINUTES;
    if (overTtl && !recoveryAllowed) {
      if (!manifestInfo) {
        return {
          blocked: false,
          rule: "marathon-quota-guard-warn",
          tokens,
          warning: `WARNING [marathon-quota-guard] (portable warn-only): omo loop command exceeded limit (tokens=${tokens}/${softThreshold}, ttl=${Math.round(elapsedMinutes)}m/${MARATHON_TTL_MINUTES}m).`,
        };
      }
      return {
        blocked: true,
        rule: "marathon-quota-guard",
        tokens,
        reason: `Blocked by marathon-quota-guard: omo infinite-loop command exceeded limit (tokens=${tokens}/${softThreshold}, ttl=${Math.round(elapsedMinutes)}m/${MARATHON_TTL_MINUTES}m). Run \`hub handoff\`.`,
      };
    }
  }

  if (tokens >= softThreshold) {
    const hardLabel = hardThreshold !== null ? String(hardThreshold) : "unlimited";
    return {
      blocked: false,
      rule: "marathon-quota-guard-warn",
      tokens,
      warning: `WARNING [marathon-quota-guard]: session tokens (${tokens}) reached tier '${tierRaw}'/${modelTier} soft threshold (${softThreshold}/${hardLabel}). Wrap up soon, update .agent-hub/STATE.md, and prepare to switch to a new chat.`,
    };
  }

  return { blocked: false, tokens };
}

function isLogLikeMarkdown(resolvedPath) {
  const baseName = path.basename(resolvedPath);
  if (ORCHESTRATOR_MD_LOG_NAME_RE.test(baseName)) {
    return { isLog: true, reason: `filename '${baseName}' matches log/dump pattern` };
  }
  let sampleText = "";
  try {
    const fd = fs.openSync(resolvedPath, "r");
    try {
      const buf = Buffer.alloc(ORCHESTRATOR_MD_SAMPLE_BYTES);
      const bytesRead = fs.readSync(fd, buf, 0, ORCHESTRATOR_MD_SAMPLE_BYTES, 0);
      sampleText = buf.subarray(0, bytesRead).toString("utf8");
    } finally {
      fs.closeSync(fd);
    }
  } catch {
    return { isLog: false, reason: "" };
  }

  const nonEmpty = sampleText
    .split(/\r?\n/)
    .filter((ln) => ln.trim().length > 0)
    .slice(0, 80);
  if (nonEmpty.length === 0) return { isLog: false, reason: "" };

  let maxLen = 0;
  let totalLen = 0;
  for (const ln of nonEmpty) {
    if (ln.length > maxLen) maxLen = ln.length;
    totalLen += ln.length;
  }
  if (maxLen > 4000) {
    return {
      isLog: true,
      reason: `contains single oversized line (${maxLen} chars, dump/minified)`,
    };
  }
  if (nonEmpty.length >= 3) {
    const avgLen = totalLen / nonEmpty.length;
    if (avgLen > 600) {
      return {
        isLog: true,
        reason: `average line length too high (${Math.floor(avgLen)} chars, dump/minified)`,
      };
    }
  }
  if (nonEmpty.length >= 8) {
    let logHits = 0;
    for (const ln of nonEmpty) {
      if (ORCHESTRATOR_MD_LOG_LINE_RE.test(ln)) logHits += 1;
    }
    if (logHits / nonEmpty.length >= 0.35) {
      return {
        isLog: true,
        reason: `content looks like a log/dump (${logHits}/${nonEmpty.length} sampled lines match log/trace/JSONL patterns)`,
      };
    }
  }
  return { isLog: false, reason: "" };
}

/**
 * Restricts orchestrator direct file reads to images and bounded, non-log Markdown.
 */
export function evaluateOrchestratorReadPolicy(
  { targetPath = "", cwd = process.cwd(), model = "", isSubagent = false } = {},
  manifestInfo = null
) {
  if (isSubagent || !manifestInfo) {
    return { blocked: false };
  }
  if (manifestInfo?.data?.role_policies?.orchestrator?.strict_orchestrator_lock === false) {
    return { blocked: false };
  }
  if (!targetPath || targetPath.includes("*") || targetPath.includes("?")) {
    return { blocked: false };
  }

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

  const resolved = path.isAbsolute(targetPath)
    ? targetPath
    : path.resolve(cwd || process.cwd(), targetPath);
  const ext = path.extname(resolved).toLowerCase();
  const baseName = path.basename(resolved);

  if (ORCHESTRATOR_IMAGE_EXTS.has(ext)) {
    return { blocked: false };
  }

  if (ORCHESTRATOR_DENIED_READ_EXTS.has(ext)) {
    return {
      blocked: true,
      rule: "orchestrator-read-policy",
      reason: `Blocked by orchestrator-read-policy: active orchestrator '${activeModel}' cannot directly read '${ext}' file '${baseName}'. Delegate extraction/indexing to a Worker (Luna/Flash) and consume a concise summary.`,
    };
  }

  if (ORCHESTRATOR_STRUCTURED_DATA_EXTS.has(ext)) {
    try {
      const st = fs.statSync(resolved);
      if (st.isFile() && st.size > ORCHESTRATOR_STRUCTURED_MAX_BYTES) {
        const kb = Math.round((st.size / 1024) * 10) / 10;
        return {
          blocked: true,
          rule: "orchestrator-read-policy",
          reason: `Blocked by orchestrator-read-policy: structured data file '${baseName}' (${kb}KB > ${ORCHESTRATOR_STRUCTURED_MAX_BYTES / 1024}KB) is too large for orchestrator direct read. Delegate to a Worker (Luna/Flash).`,
        };
      }
    } catch {
      // Missing/unreadable file passes through.
    }
    return { blocked: false };
  }

  if (ORCHESTRATOR_MD_EXTS.has(ext)) {
    if (ORCHESTRATOR_CORE_MD_RE.test(resolved)) {
      return { blocked: false };
    }
    const orchCfg = manifestInfo?.data?.role_policies?.orchestrator || {};
    const maxMdBytes =
      Number.isFinite(Number(orchCfg.max_md_bytes)) && Number(orchCfg.max_md_bytes) > 0
        ? Math.floor(Number(orchCfg.max_md_bytes))
        : ORCHESTRATOR_MD_MAX_BYTES;
    const maxMdLines =
      Number.isFinite(Number(orchCfg.max_md_lines)) && Number(orchCfg.max_md_lines) > 0
        ? Math.floor(Number(orchCfg.max_md_lines))
        : ORCHESTRATOR_MD_MAX_LINES;

    try {
      const st = fs.statSync(resolved);
      if (st.isFile()) {
        if (st.size > maxMdBytes) {
          const kb = Math.round((st.size / 1024) * 10) / 10;
          return {
            blocked: true,
            rule: "orchestrator-read-policy",
            reason: `Blocked by orchestrator-read-policy: Markdown file '${baseName}' (${kb}KB > ${Math.round(maxMdBytes / 1024)}KB limit) is too large for orchestrator direct read. Delegate indexing/summarization to a Worker (Luna/Flash).`,
          };
        }
        const logCheck = isLogLikeMarkdown(resolved);
        if (logCheck.isLog) {
          return {
            blocked: true,
            rule: "orchestrator-read-policy",
            reason: `Blocked by orchestrator-read-policy: Markdown file '${baseName}' rejected (${logCheck.reason}). Do not bypass log/dump restrictions via .md; delegate to a Worker (Luna/Flash).`,
          };
        }
        const rawBuf = fs.readFileSync(resolved);
        let lineCount = 1;
        for (let i = 0; i < rawBuf.length; i += 1) {
          if (rawBuf[i] === 0x0a) lineCount += 1;
        }
        if (lineCount > maxMdLines) {
          return {
            blocked: true,
            rule: "orchestrator-read-policy",
            reason: `Blocked by orchestrator-read-policy: Markdown file '${baseName}' (${lineCount} lines > ${maxMdLines} line limit) is too long for orchestrator direct read. Delegate to a Worker (Luna/Flash).`,
          };
        }
      }
    } catch {
      // Missing/unreadable file passes through.
    }
    return { blocked: false };
  }

  return { blocked: false };
}

/**
 * Evaluates orchestrator lock for both direct edit tools and heavy shell commands.
 */
export function evaluateOrchestratorLock(
  { toolName = "", command = "", model = "", isSubagent = false } = {},
  manifestInfo = null
) {
  if (isSubagent || !manifestInfo) {
    return { blocked: false };
  }

  if (manifestInfo?.data?.role_policies?.orchestrator?.strict_orchestrator_lock === false) {
    return { blocked: false };
  }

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
function getSubagentStatePath() {
  const hubHome = process.env.AGENT_HUB_HOME || path.join(os.homedir(), ".agent-hub");
  return path.join(hubHome, "logs", "codex-subagent-guard.json");
}

function readSubagentState() {
  try {
    const raw = fs.readFileSync(getSubagentStatePath(), "utf8");
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

function writeSubagentState(state) {
  try {
    const statePath = getSubagentStatePath();
    fs.mkdirSync(path.dirname(statePath), { recursive: true });
    fs.writeFileSync(statePath, JSON.stringify(state), "utf8");
  } catch {
    // Best-effort tracking must never block hook execution.
  }
}

function extractSubagentRecipient(toolInput) {
  if (!toolInput || typeof toolInput !== "object") return "__default__";
  for (const key of [
    "recipient",
    "Recipient",
    "agent_id",
    "agentId",
    "conversation_id",
    "conversationId",
    "target",
    "id",
    "name",
  ]) {
    const val = toolInput[key];
    if (typeof val === "string" && val.trim()) {
      return val.trim().slice(0, 120);
    }
  }
  return "__default__";
}

function evaluateSubagentAntiBloat({ toolName = "", toolInput = null, sessionId = "", projectRoot = "" } = {}) {
  const normTool = String(toolName || "").trim().toLowerCase();
  const isWaitAgent = normTool === "wait_agent" || normTool.endsWith(":wait_agent") || normTool.endsWith(".wait_agent");
  const isSendMessage = normTool === "send_message" || normTool.endsWith(":send_message") || normTool.endsWith(".send_message");
  if (!isWaitAgent && !isSendMessage) return null;

  const now = Date.now();
  const key = sessionId || projectRoot || "default";
  const rawState = readSubagentState();

  // Prune stale sessions and cap map size.
  const entries = Object.entries(rawState)
    .filter(([, v]) => v && typeof v === "object" && now - Number(v.updated_at || 0) <= SUBAGENT_STATE_TTL_MS)
    .sort((a, b) => Number(b[1].updated_at || 0) - Number(a[1].updated_at || 0))
    .slice(0, SUBAGENT_STATE_MAX_KEYS);
  const state = Object.fromEntries(entries);
  const bucket = state[key] && typeof state[key] === "object"
    ? state[key]
    : { wait_count: 0, send_counts: {}, updated_at: now };

  if (isWaitAgent) {
    bucket.wait_count = Number(bucket.wait_count || 0) + 1;
    bucket.updated_at = now;
    state[key] = bucket;
    writeSubagentState(state);
    if (bucket.wait_count >= 2) {
      return {
        rule: "wait-agent-polling-spam",
        warning: `Repeated wait_agent polling detected (${bucket.wait_count}x). Prefer reactive wakeup notifications to avoid context bloat.`,
      };
    }
    return null;
  }

  const recipient = extractSubagentRecipient(toolInput);
  const sendCounts = bucket.send_counts && typeof bucket.send_counts === "object" ? bucket.send_counts : {};
  const count = Number(sendCounts[recipient] || 0) + 1;
  sendCounts[recipient] = count;

  const recipientKeys = Object.keys(sendCounts);
  if (recipientKeys.length > SUBAGENT_STATE_MAX_RECIPIENTS) {
    delete sendCounts[recipientKeys[0]];
  }
  bucket.send_counts = sendCounts;
  bucket.updated_at = now;
  state[key] = bucket;
  writeSubagentState(state);

  if (count > SUBAGENT_REUSE_LIMIT) {
    return {
      rule: "subagent-reuse-bloat",
      warning: `Repeated send_message reuse on subagent '${recipient}' (${count}x > ${SUBAGENT_REUSE_LIMIT}). Spawn a fresh stateless worker to prevent 250k+ context snowballing.`,
    };
  }
  return null;
}

function readJsStringLiteral(src, startIdx) {
  const quote = src[startIdx];
  if (quote !== "'" && quote !== '"' && quote !== "`") return null;
  let out = "";
  for (let i = startIdx + 1; i < src.length; i++) {
    const ch = src[i];
    if (ch === "\\") {
      const next = i + 1 < src.length ? src[i + 1] : "";
      if (next === "n") out += "\n";
      else if (next === "r") out += "\r";
      else if (next === "t") out += "\t";
      else if (next) out += next;
      i += 1;
      continue;
    }
    if (ch === quote) {
      return { value: out, endIdx: i + 1 };
    }
    out += ch;
  }
  return null;
}

function findMatchingParenEnd(src, openParenIdx) {
  let depth = 1;
  let quote = null;
  for (let i = openParenIdx + 1; i < src.length; i++) {
    const ch = src[i];
    const next = i + 1 < src.length ? src[i + 1] : "";
    if (quote) {
      if (ch === "\\") {
        i += 1;
        continue;
      }
      if (ch === quote) quote = null;
      continue;
    }
    if (ch === "/" && next === "/") {
      const nl = src.indexOf("\n", i + 2);
      if (nl === -1) return src.length;
      i = nl;
      continue;
    }
    if (ch === "/" && next === "*") {
      const end = src.indexOf("*/", i + 2);
      if (end === -1) return src.length;
      i = end + 1;
      continue;
    }
    if (ch === "'" || ch === '"' || ch === "`") {
      quote = ch;
      continue;
    }
    if (ch === "(") depth += 1;
    else if (ch === ")") {
      depth -= 1;
      if (depth === 0) return i;
    }
  }
  return src.length;
}

function extractJsObjectStringProps(objStr) {
  const props = {};
  let braceDepth = 0;
  let i = 0;
  while (i < objStr.length) {
    const ch = objStr[i];
    const next = i + 1 < objStr.length ? objStr[i + 1] : "";
    if (ch === "/" && next === "/") {
      const nl = objStr.indexOf("\n", i + 2);
      i = nl === -1 ? objStr.length : nl + 1;
      continue;
    }
    if (ch === "/" && next === "*") {
      const end = objStr.indexOf("*/", i + 2);
      i = end === -1 ? objStr.length : end + 2;
      continue;
    }
    if (ch === "'" || ch === '"' || ch === "`") {
      if (braceDepth === 1) {
        const keyLit = readJsStringLiteral(objStr, i);
        if (keyLit) {
          let j = keyLit.endIdx;
          while (j < objStr.length && /\s/.test(objStr[j])) j += 1;
          if (objStr[j] === ":") {
            j += 1;
            while (j < objStr.length && /\s/.test(objStr[j])) j += 1;
            const valLit = readJsStringLiteral(objStr, j);
            if (valLit) {
              props[keyLit.value] = valLit.value;
              i = valLit.endIdx;
              continue;
            }
          }
          i = keyLit.endIdx;
          continue;
        }
      }
      const skipped = readJsStringLiteral(objStr, i);
      i = skipped ? skipped.endIdx : i + 1;
      continue;
    }
    if (ch === "{") {
      braceDepth += 1;
      i += 1;
      continue;
    }
    if (ch === "}") {
      braceDepth -= 1;
      i += 1;
      continue;
    }
    if (braceDepth === 1 && /[a-zA-Z_$]/.test(ch)) {
      const rest = objStr.slice(i);
      const km = /^([a-zA-Z_$][\w$]*)\s*:\s*/.exec(rest);
      if (km) {
        const valStart = i + km[0].length;
        const valLit = readJsStringLiteral(objStr, valStart);
        if (valLit) {
          props[km[1]] = valLit.value;
          i = valLit.endIdx;
          continue;
        }
      }
      const idm = /^[a-zA-Z_$][\w$]*/.exec(rest);
      i += idm ? idm[0].length : 1;
      continue;
    }
    i += 1;
  }
  return props;
}

function extractPatchTargetPath(patchText) {
  if (!patchText) return "";
  const m = /^\*\*\*\s+(?:Update|Add|Delete)\s+File:\s*([^\r\n]+)/m.exec(patchText);
  return m ? m[1].trim() : "";
}

/**
 * Extracts inner tool calls (e.g. tools.exec_command(...), tools.apply_patch(...))
 * from JS wrapper bodies so guard rules and orchestrator-lock cannot be bypassed.
 */
export function extractJsToolCalls(jsSource) {
  if (typeof jsSource !== "string" || !jsSource.trim()) return [];
  const calls = [];
  const callRe =
    /\btools\s*(?:(?:\?\.\s*|\.\s*)(exec_command|apply_patch|shell_command|shell|exec)|\[\s*(['"])(exec_command|apply_patch|shell_command|shell|exec)\2\s*\])\s*\(/g;
  let match;
  while ((match = callRe.exec(jsSource)) !== null) {
    const innerTool = (match[1] || match[3] || "").toLowerCase();
    const openIdx = match.index + match[0].length - 1;
    const closeIdx = findMatchingParenEnd(jsSource, openIdx);
    const argSlice = jsSource.slice(openIdx + 1, closeIdx).trim();

    let command = "";
    let targetPath = "";
    if (argSlice.startsWith("'") || argSlice.startsWith('"') || argSlice.startsWith("`")) {
      const lit = readJsStringLiteral(argSlice, 0);
      command = lit ? lit.value : argSlice;
    } else if (argSlice.startsWith("{")) {
      const props = extractJsObjectStringProps(argSlice);
      for (const k of ["cmd", "command", "script", "code", "input", "patch", "chars"]) {
        if (typeof props[k] === "string" && props[k].trim()) {
          command = props[k];
          break;
        }
      }
      for (const k of ["file_path", "path", "Path", "TargetFile", "file"]) {
        if (typeof props[k] === "string" && props[k].trim()) {
          targetPath = props[k].trim();
          break;
        }
      }
      if (!command) command = argSlice;
    } else {
      command = argSlice;
    }

    if (innerTool === "apply_patch" && !targetPath) {
      targetPath = extractPatchTargetPath(command);
    }

    calls.push({ toolName: innerTool, command, targetPath });
    callRe.lastIndex = Math.min(jsSource.length, closeIdx + 1);
  }
  return calls;
}

const MICRO_POLL_TOOLS = new Set([
  "wait",
  "write_stdin",
  "exec",
  "exec_command",
  "js",
  "js_repl",
  "node_repl",
  "mcp__node_repl",
]);
const MICRO_POLL_MIN_MS = 5000;
const COLD_CACHE_IDLE_MS = 30 * 60 * 1000;
const COLD_CACHE_MIN_TOKENS = 60000;

function extractBaseToolName(toolName = "") {
  const norm = String(toolName || "").trim().toLowerCase();
  if (!norm) return "";
  const colonIdx = norm.lastIndexOf(":");
  const dotIdx = norm.lastIndexOf(".");
  const splitIdx = Math.max(colonIdx, dotIdx);
  return splitIdx >= 0 ? norm.slice(splitIdx + 1) : norm;
}

export function evaluateSubagentForkGuard({ toolName = "", toolInput = null } = {}) {
  if (extractBaseToolName(toolName) !== "spawn_agent") {
    return { blocked: false };
  }

  let inputObj = toolInput;
  if (typeof inputObj === "string" && inputObj.trim().startsWith("{")) {
    try {
      inputObj = JSON.parse(inputObj);
    } catch {
      inputObj = null;
    }
  }
  if (!inputObj || typeof inputObj !== "object") {
    return {
      blocked: true,
      rule: "subagent-fork-guard",
      reason:
        'Blocked by subagent-fork-guard: spawn_agent must pass fork_turns="none" (or fork_context: false) to avoid copying full parent context.',
    };
  }

  const forkTurnsRaw = inputObj.fork_turns ?? inputObj.forkTurns;
  const forkContextRaw = inputObj.fork_context ?? inputObj.forkContext;
  const hasNoForkTurns =
    typeof forkTurnsRaw === "string" && forkTurnsRaw.trim().toLowerCase() === "none";
  const hasOtherForkTurns =
    forkTurnsRaw !== undefined &&
    forkTurnsRaw !== null &&
    String(forkTurnsRaw).trim() !== "" &&
    !hasNoForkTurns;
  const hasForkContextTrue = forkContextRaw === true;
  const hasForkContextFalse = forkContextRaw === false;

  if (hasForkContextTrue || hasOtherForkTurns || (!hasNoForkTurns && !hasForkContextFalse)) {
    return {
      blocked: true,
      rule: "subagent-fork-guard",
      reason:
        'Blocked by subagent-fork-guard: spawn_agent must pass fork_turns="none" (or fork_context: false) to avoid copying full parent context.',
    };
  }

  return { blocked: false };
}

export function evaluateMicroPollingGuard({ toolName = "", command = "", toolInput = null } = {}) {
  const baseTool = extractBaseToolName(toolName);
  if (!MICRO_POLL_TOOLS.has(baseTool)) {
    return { blocked: false };
  }

  const checkMs = (raw) => {
    const val = parseFiniteNumber(raw);
    return val !== null && val > 0 && val < MICRO_POLL_MIN_MS;
  };

  if (toolInput && typeof toolInput === "object") {
    if (checkMs(toolInput.yield_time_ms ?? toolInput.yieldTimeMs)) {
      return {
        blocked: true,
        rule: "micro-polling-guard",
        reason:
          "Blocked by micro-polling-guard: wait/yield_time_ms (<5000ms) burns full context per poll. Use >= 5000ms (preferably 10000ms+) or wait for completion.",
      };
    }
    if (baseTool === "wait") {
      for (const key of ["timeout_ms", "timeoutMs", "duration_ms", "durationMs"]) {
        if (checkMs(toolInput[key])) {
          return {
            blocked: true,
            rule: "micro-polling-guard",
            reason:
              "Blocked by micro-polling-guard: wait/yield_time_ms (<5000ms) burns full context per poll. Use >= 5000ms (preferably 10000ms+) or wait for completion.",
          };
        }
      }
    }
  }

  if (typeof command === "string" && command.trim()) {
    const yieldRe = /["']?yield_time_ms["']?\s*[:=]\s*(\d+)/gi;
    let m;
    while ((m = yieldRe.exec(command)) !== null) {
      if (checkMs(m[1])) {
        return {
          blocked: true,
          rule: "micro-polling-guard",
          reason:
            "Blocked by micro-polling-guard: wait/yield_time_ms (<5000ms) burns full context per poll. Use >= 5000ms (preferably 10000ms+) or wait for completion.",
        };
      }
    }
    if (baseTool === "wait") {
      const waitRe = /["']?(?:timeout_ms|duration_ms|yield_time_ms)["']?\s*[:=]\s*(\d+)/gi;
      while ((m = waitRe.exec(command)) !== null) {
        if (checkMs(m[1])) {
          return {
            blocked: true,
            rule: "micro-polling-guard",
            reason:
              "Blocked by micro-polling-guard: wait/yield_time_ms (<5000ms) burns full context per poll. Use >= 5000ms (preferably 10000ms+) or wait for completion.",
          };
        }
      }
    }
  }

  return { blocked: false };
}

export function evaluateColdCacheIdle({
  cwd = "",
  sessionId = "",
  threadId = "",
  transcriptPath = "",
  sessionTokens,
  lastEventTsMs,
  isSubagent = false,
  nowMs = Date.now(),
} = {}) {
  if (isSubagent) return null;

  let tokens = parseFiniteNumber(sessionTokens);
  let eventTsMs = parseFiniteNumber(lastEventTsMs);

  if ((tokens === null || eventTsMs === null) && lastEventTsMs === undefined) {
    const rollout = readCodexRolloutMeta({ cwd, sessionId, threadId, transcriptPath });
    if (tokens === null && rollout.sessionTokens !== null) {
      tokens = rollout.sessionTokens;
    }
    if (eventTsMs === null && rollout.lastEventTsMs !== null) {
      eventTsMs = rollout.lastEventTsMs;
    }
  }

  if (tokens === null || tokens < COLD_CACHE_MIN_TOKENS) return null;
  if (eventTsMs === null || eventTsMs <= 0) return null;

  const idleMs = nowMs - eventTsMs;
  if (idleMs < COLD_CACHE_IDLE_MS) return null;

  const idleMinutes = Math.floor(idleMs / 60000);
  return {
    rule: "cold-cache-idle-warn",
    tokens,
    idleMinutes,
    warning: `WARNING [cold-cache-idle-warn]: session was idle for ${idleMinutes}m (prompt cache expired) at ${tokens} tokens. Update .agent-hub/STATE.md before heavy work and ask the user to switch to a fresh chat or run /compact.`,
  };
}

export function evaluateSpawnAgentGuard({ toolName = "", toolInput = null } = {}) {
  const normTool = String(toolName || "").trim().toLowerCase();
  const isSpawn =
    normTool === "spawn_agent" ||
    normTool.endsWith(":spawn_agent") ||
    normTool.endsWith(".spawn_agent");
  if (!isSpawn || !toolInput || typeof toolInput !== "object") {
    return null;
  }

  const agentType = String(
    toolInput.agent_type ?? toolInput.agentType ?? toolInput.type ?? ""
  )
    .trim()
    .toLowerCase();
  const subModel = String(
    toolInput.model ?? toolInput.model_name ?? toolInput.modelName ?? ""
  ).trim();

  if (agentType === "worker" && !subModel) {
    return {
      rule: "spawn-agent-worker-model",
      warning:
        'WARNING [spawn-agent-guard]: spawn_agent with agent_type="worker" has empty/null model and risks inheriting an expensive orchestrator model. Use agent_type="lazycodex-worker-medium" or set model="gpt-6-luna" with fork_turns="none" (fork_context: false).',
    };
  }

  if (agentType === "worker" && subModel && classifyModelTier(subModel) === "heavy") {
    return {
      rule: "spawn-agent-worker-model",
      warning:
        `WARNING [spawn-agent-guard]: spawn_agent with agent_type="worker" specifies heavy model '${subModel}'. Prefer agent_type="lazycodex-worker-medium" or model="gpt-6-luna" with fork_turns="none" (fork_context: false).`,
    };
  }

  return null;
}

export function evaluateToolCall({
  toolName = "",
  command = "",
  model = "",
  cwd,
  sessionTokens,
  sessionStartedAt,
  sessionTtlMinutes,
  tier,
  targetPath = "",
  sessionId = "",
  threadId = "",
  transcriptPath = "",
  lastEventTsMs,
  nowMs,
  isSubagent = false,
  toolInput = null,
  _skipJsExtract = false,
} = {}) {
  const effectiveCwd = cwd || process.cwd();
  const manifestInfo = findProjectManifest(effectiveCwd);
  const unwrappedCommand =
    typeof command === "string" && command.trim() ? unwrapShellCommand(command) : command;

  const selfModDecision = evaluateSelfModificationLock(command);
  if (selfModDecision.blocked) return selfModDecision;

  const forkGuardDecision = evaluateSubagentForkGuard({ toolName, toolInput });
  if (forkGuardDecision.blocked) return forkGuardDecision;

  const microPollDecision = evaluateMicroPollingGuard({
    toolName,
    command: unwrappedCommand,
    toolInput,
  });
  if (microPollDecision.blocked) return microPollDecision;

  const quotaDecision = evaluateMarathonQuota(
    unwrappedCommand,
    {
      cwd: effectiveCwd,
      toolName,
      targetPath,
      sessionId,
      sessionTokens,
      sessionStartedAt,
      sessionTtlMinutes,
      tier,
      model,
    },
    manifestInfo
  );
  if (quotaDecision.blocked) return quotaDecision;

  const lockDecision = evaluateOrchestratorLock(
    { toolName, command: unwrappedCommand, model, isSubagent },
    manifestInfo
  );
  if (lockDecision.blocked) return lockDecision;

  const normalizedTool = String(toolName || "").trim().toLowerCase();
  if (normalizedTool && READ_ONLY_TOOLS.has(normalizedTool) && targetPath) {
    const readPolicyDecision = evaluateOrchestratorReadPolicy(
      { targetPath, cwd: effectiveCwd, model, isSubagent },
      manifestInfo
    );
    if (readPolicyDecision.blocked) return readPolicyDecision;
  }

  const warnings = [];
  if (quotaDecision.warning) warnings.push(quotaDecision.warning);

  const coldCacheWarning = evaluateColdCacheIdle({
    cwd: effectiveCwd,
    sessionId,
    threadId,
    transcriptPath,
    sessionTokens: quotaDecision.tokens ?? sessionTokens,
    lastEventTsMs,
    isSubagent,
    nowMs: nowMs ?? Date.now(),
  });
  if (coldCacheWarning) warnings.push(coldCacheWarning.warning);

  const spawnWarning = evaluateSpawnAgentGuard({ toolName, toolInput });
  if (spawnWarning) warnings.push(spawnWarning.warning);

  const subagentWarning = evaluateSubagentAntiBloat({
    toolName,
    toolInput,
    sessionId,
    projectRoot: manifestInfo?.projectRoot || "",
  });
  if (subagentWarning) warnings.push(subagentWarning.warning);

  if (!_skipJsExtract && typeof command === "string" && command.trim()) {
    const jsCalls = extractJsToolCalls(command);
    for (const inner of jsCalls) {
      const innerDecision = evaluateToolCall({
        toolName: inner.toolName,
        command: inner.command,
        targetPath: inner.targetPath || targetPath,
        model,
        cwd: effectiveCwd,
        sessionTokens,
        sessionStartedAt,
        sessionTtlMinutes,
        tier,
        sessionId,
        threadId,
        transcriptPath,
        lastEventTsMs: null,
        isSubagent,
        _skipJsExtract: true,
      });
      if (innerDecision.blocked) {
        return innerDecision;
      }
      if (innerDecision.warning) {
        warnings.push(innerDecision.warning);
      }
    }
  }

  if (typeof command === "string" && command.trim()) {
    const shellRes = evaluateShellCommand(unwrappedCommand, {
      cwd: effectiveCwd,
      model,
      isSubagent,
      skipPolicyChecks: true,
      manifestInfo,
    });
    if (shellRes.blocked) {
      return shellRes;
    }
    if (shellRes.warning) warnings.push(shellRes.warning);
    const mergedWarning = warnings.length > 0 ? warnings.join("\n") : undefined;
    return {
      ...shellRes,
      rule:
        quotaDecision.rule ||
        coldCacheWarning?.rule ||
        spawnWarning?.rule ||
        subagentWarning?.rule ||
        shellRes.rule,
      warning: mergedWarning,
      tokens: quotaDecision.tokens,
    };
  }

  const mergedWarning = warnings.length > 0 ? warnings.join("\n") : undefined;
  return {
    blocked: false,
    rule:
      spawnWarning?.rule ||
      subagentWarning?.rule ||
      coldCacheWarning?.rule ||
      quotaDecision.rule,
    warning: mergedWarning,
    tokens: quotaDecision.tokens,
  };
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

  // Unity Pack Rule (b): Block polling loops checking Unity processes/logs
  if (
    (UNITY_PROC_RE.test(effectiveCommand) &&
      ((UNITY_PROC_QUERY_RE.test(effectiveCommand) &&
        (UNITY_LOOP_OR_TAIL_RE.test(effectiveCommand) || UNITY_SLEEP_RE.test(effectiveCommand))) ||
        UNITY_SLEEP_RE.test(effectiveCommand))) ||
    (UNITY_POLL_LOG_RE.test(effectiveCommand) && UNITY_LOG_TAIL_RE.test(effectiveCommand))
  ) {
    return {
      blocked: true,
      rule: "unity-polling-loop",
      reason:
        "Blocked Unity process/log polling loop. Run Unity -batchmode synchronously via MCP `hub_exec` or use `Wait-Process` instead.",
    };
  }

  // Unity Pack Rule (d): Block shell commands dumping base64-encoded images/audio to stdout
  if (
    B64_ENCODE_RE.test(effectiveCommand) &&
    B64_MEDIA_HINT_RE.test(effectiveCommand) &&
    !REDIRECT_WRITE_RE.test(stripped) &&
    !B64_FILE_WRITE_HINT_RE.test(effectiveCommand)
  ) {
    return {
      blocked: true,
      rule: "base64-media-stdout",
      reason:
        "Blocked dumping base64-encoded image/audio directly to stdout. Write artifacts to `.omo/tmp/` files instead.",
    };
  }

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
            "Blocked multi-file Get-Content/gc command. Prefer MCP `hub_read` (line ranges) or `hub_search` instead of shell file reads.",
        };
      }
    }
  }
  if (readCount >= 2) {
    return {
      blocked: true,
      rule: "chained-file-read",
      reason:
        `Blocked chained/multiple file read commands (${readCount}x Get-Content/gc/type/cat). Prefer MCP \`hub_read\` or \`hub_search\` (or \`hub_exec\`) instead of chained shell reads.`,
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

      // Rule 4 (a): Block orchestrator-read-policy violations and unbounded Get-Content/gc/type/cat
      if (READ_CMD_RE.test(stageStripped)) {
        const target = extractReadTarget(stage);
        if (target) {
          const shellManifestInfo =
            options.manifestInfo !== undefined ? options.manifestInfo : findProjectManifest(cwd);
          const readPolicyDecision = evaluateOrchestratorReadPolicy(
            {
              targetPath: target,
              cwd,
              model: options.model || "",
              isSubagent: Boolean(options.isSubagent),
            },
            shellManifestInfo
          );
          if (readPolicyDecision.blocked) {
            return readPolicyDecision;
          }
        }
        const hasInlineLimit = LINE_LIMIT_INLINE_RE.test(stageStripped);
        const hasPipeLimit = downstream.some((s) => LINE_LIMIT_PIPE_RE.test(s));
        if (!hasInlineLimit && !hasPipeLimit) {
          if (target && UNITY_YAML_EXT_RE.test(target) && isFileLargerThan(target, cwd, UNITY_YAML_MAX_BYTES)) {
            return {
              blocked: true,
              rule: "unity-large-yaml-read",
              reason:
                `Blocked unbounded read of Unity YAML file (>4KB): ${target}. Prefer MCP \`hub_search\` or ranged \`hub_read\` (start_line/end_line).`,
            };
          }
          if (isLargeFile(target, cwd)) {
            return {
              blocked: true,
              rule: "unbounded-file-read",
              reason:
                `Blocked unbounded read of large file (>16KB): ${target}. Prefer MCP \`hub_read\` (start_line/end_line) or add -TotalCount/-Tail or pipe to Select-Object -First / head / tail.`,
            };
          }
        }
      }

      // Unity Pack Rule (a): Block copying Unity Library cache/DataStore directories
      if (UNITY_COPY_CMD_RE.test(stageStripped) && UNITY_LIBRARY_CACHE_RE.test(stage)) {
        return {
          blocked: true,
          rule: "unity-library-copy",
          reason:
            "Blocked copying Unity Library cache/DataStore artifacts (Library/DataStore, PackageCache, PlayerDataCache, ArtifactDB, SourceAssetDB, UDSData_).",
        };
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
              "Blocked unbounded rg command. Prefer MCP `hub_search` (or `hub_exec`), or add -m/--max-count / pipe to Select-Object -First.",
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

  const manifestInfo =
    options.manifestInfo !== undefined ? options.manifestInfo : findProjectManifest(cwd);
  if (manifestInfo && NOISY_TEST_NUDGE_RE.test(stripped)) {
    return {
      blocked: false,
      rule: "prefer-hub-exec",
      warning:
        "Tip: In Partispanya-managed repos, prefer hub_exec for noisy test/build commands (output filtering + raw_store recovery).",
    };
  }

  return { blocked: false };
}
