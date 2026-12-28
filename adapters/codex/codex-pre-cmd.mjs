// Codex PreToolUse hook adapter (zero-dependency Node ESM, <20ms).
// Handles both shell commands and direct edit tools (even when command is empty).
// Logs every call (allow & deny) to AGENT_HUB_HOME or ~/.agent-hub/logs/hooks.jsonl.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  evaluateToolCall,
  extractJsToolCalls,
  findProjectManifest,
  readCodexRolloutMeta,
} from "./guard-rules.mjs";

const MAX_LOG_CMD_LEN = 240;

function getLogPath() {
  const hubHome = process.env.AGENT_HUB_HOME || path.join(os.homedir(), ".agent-hub");
  return path.join(hubHome, "logs", "hooks.jsonl");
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
  if (!manifestInfo) return;
  const projectRoot = manifestInfo.projectRoot;

  const targetPath = extractTargetPath(payload);
  const sessionId = extractSessionId(payload);
  let model = extractModel(payload);
  const hasPayloadTokens = Object.prototype.hasOwnProperty.call(payload, "session_tokens");
  const envTokensRaw = process.env.AGENT_HUB_SESSION_TOKENS;
  const hasEnvTokens = typeof envTokensRaw === "string" && envTokensRaw.trim() !== "";
  let sessionTokens = hasPayloadTokens
    ? payload.session_tokens
    : hasEnvTokens
      ? envTokensRaw
      : undefined;

  if (!hasPayloadTokens && !hasEnvTokens) {
    const rolloutMeta = readCodexRolloutMeta({ cwd, sessionId });
    if (rolloutMeta.sessionTokens !== null) {
      sessionTokens = rolloutMeta.sessionTokens;
    }
    if (!model && rolloutMeta.model) {
      model = rolloutMeta.model;
    }
  }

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
    toolInput: payload.tool_input || payload.input || payload.toolCall?.args || null,
    _skipJsExtract: true,
  });

  if (!decision.blocked && command) {
    const jsCalls = extractJsToolCalls(command);
    if (jsCalls.length > 0) {
      const mergedWarnings = decision.warning ? [decision.warning] : [];
      for (const inner of jsCalls) {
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

  appendLog({
    ts: new Date().toISOString(),
    agent: "codex",
    hook: "PreToolUse",
    tool: toolName,
    cwd: cwd || process.cwd(),
    project_root: projectRoot,
    model: model || null,
    session_tokens: decision.tokens ?? (typeof sessionTokens === "number" ? sessionTokens : null),
    decision: decision.blocked ? "deny" : "allow",
    rule: decision.rule || null,
    reason: decision.reason || decision.warning || null,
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
  } else if (decision.warning) {
    const out = {
      hookSpecificOutput: {
        hookEventName: "PreToolUse",
        permissionDecision: "allow",
        permissionDecisionReason: decision.warning,
      },
    };
    process.stdout.write(JSON.stringify(out));
  }
}

main();
