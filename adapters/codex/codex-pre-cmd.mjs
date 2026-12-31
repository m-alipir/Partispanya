// Codex PreToolUse hook adapter (zero-dependency Node ESM, <20ms).
// Handles both shell commands and direct edit tools (even when command is empty).
// Logs every call (allow & deny) to AGENT_HUB_HOME or ~/.agent-hub/logs/hooks.jsonl.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  EDIT_TOOLS,
  estimateProjectTierAndPreset,
  evaluateToolCall,
  extractJsToolCalls,
  findProjectManifest,
  isExcludedRootDir,
  isIgnoredProject,
  readCodexRolloutMeta,
  readGlobalConfig,
} from "./guard-rules.mjs";

const MAX_LOG_CMD_LEN = 240;
const DEFAULT_WARN_COOLDOWN_SEC = 300;
const WARN_TOKEN_JUMP = 15000;
const MAX_WARN_STATE_ENTRIES = 64;

function getHubHome() {
  return process.env.AGENT_HUB_HOME || path.join(os.homedir(), ".agent-hub");
}

function getLogPath() {
  return path.join(getHubHome(), "logs", "hooks.jsonl");
}

function getWarnCooldownSec() {
  const raw = process.env.AGENT_HUB_WARN_COOLDOWN_SEC;
  if (raw === undefined || raw === null || String(raw).trim() === "") {
    return DEFAULT_WARN_COOLDOWN_SEC;
  }
  const parsed = Number(raw);
  if (!Number.isFinite(parsed) || parsed < 0) {
    return DEFAULT_WARN_COOLDOWN_SEC;
  }
  return parsed;
}

function getWarnStateCandidates() {
  return [
    path.join(getHubHome(), "logs", "codex-warn-state.json"),
    path.join(os.tmpdir(), "codex-warn-state.json"),
  ];
}

function readWarnState() {
  for (const filePath of getWarnStateCandidates()) {
    try {
      if (!fs.existsSync(filePath)) continue;
      const parsed = JSON.parse(fs.readFileSync(filePath, "utf8"));
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parsed;
      }
    } catch {
      // Ignore unreadable or corrupted state file.
    }
  }
  return {};
}

function writeWarnState(state) {
  for (const filePath of getWarnStateCandidates()) {
    try {
      fs.mkdirSync(path.dirname(filePath), { recursive: true });
      fs.writeFileSync(filePath, `${JSON.stringify(state)}\n`, "utf8");
      return;
    } catch {
      // Fall back to next candidate (e.g. os.tmpdir()).
    }
  }
}

function makeWarnKey(projectRoot, sessionId, rule) {
  const normRoot = path.resolve(projectRoot || "").toLowerCase();
  const sess = (sessionId || "").trim() || "default";
  return `${normRoot}::${sess}::${rule}`;
}

function shouldEmitQuotaWarning({ projectRoot, sessionId, rule, tokens, nowMs }) {
  const cooldownSec = getWarnCooldownSec();
  if (cooldownSec <= 0) return true;

  const key = makeWarnKey(projectRoot, sessionId, rule);
  const state = readWarnState();
  const prev = state[key];
  const currentTokens = typeof tokens === "number" && Number.isFinite(tokens) ? tokens : null;

  if (prev && typeof prev === "object") {
    const elapsedMs = nowMs - Number(prev.ts || 0);
    const cooldownMs = cooldownSec * 1000;
    const prevTokens =
      typeof prev.tokens === "number" && Number.isFinite(prev.tokens) ? prev.tokens : null;
    const tokenJump =
      currentTokens !== null && prevTokens !== null ? currentTokens - prevTokens : 0;

    if (elapsedMs >= 0 && elapsedMs < cooldownMs && tokenJump < WARN_TOKEN_JUMP) {
      return false;
    }
  }

  state[key] = { ts: nowMs, tokens: currentTokens };
  const keys = Object.keys(state);
  if (keys.length > MAX_WARN_STATE_ENTRIES) {
    keys
      .sort((a, b) => Number(state[a]?.ts || 0) - Number(state[b]?.ts || 0))
      .slice(0, keys.length - MAX_WARN_STATE_ENTRIES)
      .forEach((k) => {
        delete state[k];
      });
  }
  writeWarnState(state);
  return true;
}

function shouldEmitOnceWarning({ projectRoot, sessionId, rule, nowMs }) {
  const key = makeWarnKey(projectRoot, sessionId, rule);
  const state = readWarnState();
  if (state[key] && typeof state[key] === "object") {
    return false;
  }
  state[key] = { ts: nowMs, once: true };
  const keys = Object.keys(state);
  if (keys.length > MAX_WARN_STATE_ENTRIES) {
    keys
      .sort((a, b) => Number(state[a]?.ts || 0) - Number(state[b]?.ts || 0))
      .slice(0, keys.length - MAX_WARN_STATE_ENTRIES)
      .forEach((k) => {
        delete state[k];
      });
  }
  writeWarnState(state);
  return true;
}

function appendLog(entry) {
  try {
    const logPath = getLogPath();
    fs.mkdirSync(path.dirname(logPath), { recursive: true });
    fs.appendFileSync(logPath, `${JSON.stringify(entry)}\n`, "utf8");
  } catch {
    // Logging must never block or break hook execution.
  }
}

const COMMAND_KEYS = [
  "command",
  "cmd",
  "script",
  "code",
  "source",
  "expression",
  "js",
  "input",
  "chars",
];

function extractCommand(payload) {
  if (!payload || typeof payload !== "object") return "";
  if (typeof payload.tool_input === "string") return payload.tool_input;
  if (typeof payload.input === "string") return payload.input;
  for (const container of [payload.tool_input, payload.input, payload.toolCall?.args, payload]) {
    if (!container || typeof container !== "object") continue;
    for (const key of COMMAND_KEYS) {
      if (typeof container[key] === "string" && container[key]) {
        return container[key];
      }
    }
  }
  return "";
}

function extractToolName(payload) {
  if (!payload || typeof payload !== "object") return "unknown";
  if (typeof payload.tool_name === "string" && payload.tool_name) return payload.tool_name;
  if (typeof payload.tool === "string" && payload.tool) return payload.tool;
  if (payload.toolCall && typeof payload.toolCall.name === "string") return payload.toolCall.name;
  return "unknown";
}

function extractTargetPath(payload) {
  if (!payload || typeof payload !== "object") return "";
  for (const container of [payload.tool_input, payload.input, payload.toolCall?.args, payload]) {
    if (!container || typeof container !== "object") continue;
    for (const key of ["file_path", "path", "Path", "TargetFile", "file"]) {
      if (typeof container[key] === "string" && container[key].trim()) {
        return container[key].trim();
      }
    }
  }
  return "";
}

function extractSessionId(payload) {
  if (payload && typeof payload === "object") {
    if (typeof payload.session_id === "string" && payload.session_id.trim()) {
      return payload.session_id.trim();
    }
    if (typeof payload.sessionId === "string" && payload.sessionId.trim()) {
      return payload.sessionId.trim();
    }
  }
  return (process.env.CODEX_SESSION_ID || process.env.AGENT_HUB_SESSION_ID || "").trim();
}

function extractThreadId(payload) {
  if (payload && typeof payload === "object") {
    for (const key of ["thread_id", "threadId", "rollout_id", "rolloutId"]) {
      if (typeof payload[key] === "string" && payload[key].trim()) {
        return payload[key].trim();
      }
    }
  }
  return (process.env.CODEX_THREAD_ID || "").trim();
}

function extractTranscriptPath(payload) {
  if (payload && typeof payload === "object") {
    for (const key of ["transcript_path", "transcriptPath", "rollout_path", "rolloutPath"]) {
      if (typeof payload[key] === "string" && payload[key].trim()) {
        return payload[key].trim();
      }
    }
  }
  return "";
}

function extractExplicitSubagent(payload) {
  if (payload && typeof payload === "object") {
    if (typeof payload.is_subagent === "boolean") return payload.is_subagent;
    if (typeof payload.isSubagent === "boolean") return payload.isSubagent;
    if (payload.parent_thread_id || payload.parentThreadId || payload.forked_from_id) {
      return true;
    }
    const src = payload.source;
    if (src && typeof src === "object" && Object.prototype.hasOwnProperty.call(src, "subagent")) {
      return true;
    }
    if (typeof src === "string" && src.toLowerCase().includes("subagent")) {
      return true;
    }
  }
  if (process.env.CODEX_IS_SUBAGENT === "1" || process.env.AGENT_HUB_IS_SUBAGENT === "1") {
    return true;
  }
  return null;
}

function extractLastEventTsMs(payload) {
  if (payload && typeof payload === "object") {
    for (const key of ["last_event_ts_ms", "lastEventTsMs", "last_event_at", "lastEventAt"]) {
      const raw = payload[key];
      if (typeof raw === "number" && Number.isFinite(raw) && raw > 0) {
        return raw > 1e12 ? raw : raw * 1000;
      }
      if (typeof raw === "string" && raw.trim()) {
        const asNum = Number(raw.trim());
        if (Number.isFinite(asNum) && asNum > 0) {
          return asNum > 1e12 ? asNum : asNum * 1000;
        }
        const parsed = Date.parse(raw.trim());
        if (!Number.isNaN(parsed) && parsed > 0) return parsed;
      }
    }
  }
  return null;
}

function extractModel(payload) {
  if (payload && typeof payload === "object") {
    if (typeof payload.model === "string" && payload.model.trim()) return payload.model.trim();
    if (typeof payload.model_name === "string" && payload.model_name.trim()) {
      return payload.model_name.trim();
    }
  }
  return (process.env.AGENT_HUB_ACTIVE_MODEL || process.env.CODEX_MODEL || "").trim();
}

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) {
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString("utf8");
}

async function main() {
  const startMs = Date.now();
  if (process.env.PARTISPANYA_DISABLED === "1") return;

  const raw = await readStdin();
  if (!raw.trim()) return;

  let payload;
  try {
    payload = JSON.parse(raw);
  } catch {
    return;
  }

  const command = extractCommand(payload);
  const toolName = extractToolName(payload);
  if (!command && toolName === "unknown") return;

  const cwd = typeof payload.cwd === "string" ? payload.cwd : process.cwd();
  const manifestInfo = findProjectManifest(cwd);
  const globalConfig = manifestInfo ? null : readGlobalConfig();
  if (!manifestInfo && globalConfig.install_mode === "project_only") return;
  const projectRoot = manifestInfo ? manifestInfo.projectRoot : null;
  const isPortableMode = !manifestInfo;

  const targetPath = extractTargetPath(payload);
  const sessionId = extractSessionId(payload);
  const threadId = extractThreadId(payload);
  const transcriptPath = extractTranscriptPath(payload);
  let isSubagent = extractExplicitSubagent(payload);
  let model = extractModel(payload);
  const hasPayloadTokens = Object.prototype.hasOwnProperty.call(payload, "session_tokens");
  const envTokensRaw = process.env.AGENT_HUB_SESSION_TOKENS;
  const hasEnvTokens = typeof envTokensRaw === "string" && envTokensRaw.trim() !== "";
  let sessionTokens = hasPayloadTokens
    ? payload.session_tokens
    : hasEnvTokens
      ? envTokensRaw
      : undefined;

  let lastEventTsMs = extractLastEventTsMs(payload);

  if ((!hasPayloadTokens && !hasEnvTokens) || isSubagent === null || lastEventTsMs === null) {
    const rolloutMeta = readCodexRolloutMeta({ cwd, sessionId, threadId, transcriptPath });
    if (!hasPayloadTokens && !hasEnvTokens && rolloutMeta.sessionTokens !== null) {
      sessionTokens = rolloutMeta.sessionTokens;
    }
    if (!model && rolloutMeta.model) {
      model = rolloutMeta.model;
    }
    if (isSubagent === null) {
      isSubagent = Boolean(rolloutMeta.isSubagent);
    }
    if (lastEventTsMs === null && rolloutMeta.lastEventTsMs !== null) {
      lastEventTsMs = rolloutMeta.lastEventTsMs;
    }
  }
  isSubagent = Boolean(isSubagent);

  const sessionStartedAt =
    payload.session_started_at !== undefined
      ? payload.session_started_at
      : process.env.AGENT_HUB_SESSION_STARTED_AT;
  const sessionTtlMinutes =
    payload.session_ttl_minutes !== undefined
      ? payload.session_ttl_minutes
      : process.env.AGENT_HUB_SESSION_TTL_MINUTES;

  let decision = evaluateToolCall({
    toolName,
    command,
    model,
    cwd,
    sessionTokens,
    sessionStartedAt,
    sessionTtlMinutes,
    tier: typeof payload.tier === "string" ? payload.tier : undefined,
    targetPath,
    sessionId,
    threadId,
    transcriptPath,
    lastEventTsMs,
    isSubagent,
    toolInput: payload.tool_input || payload.input || payload.toolCall?.args || null,
    _skipJsExtract: true,
  });

  let hasEditTool = EDIT_TOOLS.has(String(toolName || "").trim().toLowerCase());
  if (!decision.blocked && command) {
    const jsCalls = extractJsToolCalls(command);
    if (jsCalls.length > 0) {
      const mergedWarnings = decision.warning ? [decision.warning] : [];
      for (const inner of jsCalls) {
        if (EDIT_TOOLS.has(String(inner.toolName || "").trim().toLowerCase())) {
          hasEditTool = true;
        }
        const innerDecision = evaluateToolCall({
          toolName: inner.toolName,
          command: inner.command,
          targetPath: inner.targetPath || targetPath,
          model,
          cwd,
          sessionTokens,
          sessionStartedAt,
          sessionTtlMinutes,
          tier: typeof payload.tier === "string" ? payload.tier : undefined,
          sessionId,
          threadId,
          transcriptPath,
          lastEventTsMs: null,
          isSubagent,
          _skipJsExtract: true,
        });
        if (innerDecision.blocked) {
          decision = innerDecision;
          break;
        }
        if (innerDecision.warning) {
          mergedWarnings.push(innerDecision.warning);
        }
      }
      if (!decision.blocked && mergedWarnings.length > 0) {
        decision = {
          ...decision,
          warning: [...new Set(mergedWarnings)].join("\n"),
        };
      }
    }
  }

  const effectiveTokens =
    typeof decision.tokens === "number" && Number.isFinite(decision.tokens)
      ? decision.tokens
      : typeof sessionTokens === "number" && Number.isFinite(sessionTokens)
        ? sessionTokens
        : sessionTokens !== undefined && sessionTokens !== null && Number.isFinite(Number(sessionTokens))
          ? Number(sessionTokens)
          : null;

  let warningToEmit = !decision.blocked && decision.warning ? decision.warning : "";
  let warningSuppressed = false;
  let emittedRule = decision.rule || null;
  const nowMs = Date.now();
  if (warningToEmit && warningToEmit.includes("WARNING [marathon-quota-guard]")) {
    const emitQuota = shouldEmitQuotaWarning({
      projectRoot: projectRoot || cwd,
      sessionId,
      rule: "marathon-quota-guard-warn",
      tokens: effectiveTokens,
      nowMs,
    });
    if (!emitQuota) {
      const remainingLines = warningToEmit
        .split(/\r?\n/)
        .filter((line) => !line.includes("WARNING [marathon-quota-guard]"));
      warningToEmit = remainingLines.join("\n").trim();
      warningSuppressed = true;
    }
  }
  if (warningToEmit && warningToEmit.includes("WARNING [cold-cache-idle-warn]")) {
    const emitIdle = shouldEmitQuotaWarning({
      projectRoot: projectRoot || cwd,
      sessionId,
      rule: "cold-cache-idle-warn",
      tokens: effectiveTokens,
      nowMs,
    });
    if (!emitIdle) {
      const remainingLines = warningToEmit
        .split(/\r?\n/)
        .filter((line) => !line.includes("WARNING [cold-cache-idle-warn]"));
      warningToEmit = remainingLines.join("\n").trim();
      warningSuppressed = true;
    }
  }

  if (
    isPortableMode &&
    !decision.blocked &&
    hasEditTool &&
    globalConfig.install_mode !== "project_only" &&
    globalConfig.prompt_uninitialized !== false &&
    !isExcludedRootDir(cwd) &&
    !isIgnoredProject(cwd, globalConfig)
  ) {
    const emitNudge = shouldEmitOnceWarning({
      projectRoot: cwd,
      sessionId,
      rule: "smart-init-nudge",
      nowMs: Date.now(),
    });
    if (emitNudge) {
      const { tier, preset } = estimateProjectTierAndPreset(cwd);
      const nudge = `Partispanya is not initialized in this folder (estimated tier: ${tier}, recommended preset: ${preset}). Ask the user whether to initialize with \`hub init --local-only --preset ${preset}\` or skip with \`hub ignore\`. (No .agent-hub/ files were created.)`;
      warningToEmit = warningToEmit ? `${warningToEmit}\n${nudge}` : nudge;
      emittedRule = emittedRule || "smart-init-nudge";
    }
  }

  appendLog({
    ts: new Date().toISOString(),
    agent: "codex",
    hook: "PreToolUse",
    tool: toolName,
    cwd: cwd || process.cwd(),
    project_root: projectRoot,
    portable_mode: isPortableMode || undefined,
    model: model || null,
    is_subagent: isSubagent || undefined,
    session_tokens: effectiveTokens,
    decision: decision.blocked ? "deny" : "allow",
    rule: emittedRule,
    reason: decision.reason || warningToEmit || decision.warning || null,
    warning_suppressed: warningSuppressed || undefined,
    duration_ms: Date.now() - startMs,
    cmd: command.slice(0, MAX_LOG_CMD_LEN),
  });

  if (decision.blocked) {
    const out = {
      hookSpecificOutput: {
        hookEventName: "PreToolUse",
        permissionDecision: "deny",
        permissionDecisionReason: decision.reason,
      },
    };
    process.stdout.write(JSON.stringify(out));
  } else if (warningToEmit) {
    const out = {
      systemMessage: warningToEmit,
    };
    process.stdout.write(JSON.stringify(out));
  }
}

main();
