// Codex PreToolUse hook adapter (zero-dependency Node ESM, <20ms).
// Handles both shell commands and direct edit tools (even when command is empty).
// Logs every call (allow & deny) to AGENT_HUB_HOME or ~/.agent-hub/logs/hooks.jsonl.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { evaluateToolCall, findProjectManifest } from "./guard-rules.mjs";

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

function extractCommand(payload) {
  if (!payload || typeof payload !== "object") return "";
  const ti = payload.tool_input;
  if (ti && typeof ti === "object") {
    if (typeof ti.command === "string") return ti.command;
    if (typeof ti.cmd === "string") return ti.cmd;
    if (typeof ti.script === "string") return ti.script;
    if (typeof ti.input === "string") return ti.input;
    // unified_exec write_stdin payload
    if (typeof ti.chars === "string") return ti.chars;
  }
  const inp = payload.input;
  if (inp && typeof inp === "object") {
    if (typeof inp.command === "string") return inp.command;
    if (typeof inp.cmd === "string") return inp.cmd;
    if (typeof inp.chars === "string") return inp.chars;
  }
  if (typeof payload.command === "string") return payload.command;
  if (typeof payload.cmd === "string") return payload.cmd;
  if (typeof payload.chars === "string") return payload.chars;
  return "";
}

function extractToolName(payload) {
  if (!payload || typeof payload !== "object") return "unknown";
  if (typeof payload.tool_name === "string" && payload.tool_name) return payload.tool_name;
  if (typeof payload.tool === "string" && payload.tool) return payload.tool;
  if (payload.toolCall && typeof payload.toolCall.name === "string") return payload.toolCall.name;
  return "unknown";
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

  const model = extractModel(payload);
  const sessionTokens =
    payload.session_tokens !== undefined ? payload.session_tokens : process.env.AGENT_HUB_SESSION_TOKENS;
  const sessionStartedAt =
    payload.session_started_at !== undefined
      ? payload.session_started_at
      : process.env.AGENT_HUB_SESSION_STARTED_AT;
  const sessionTtlMinutes =
    payload.session_ttl_minutes !== undefined
      ? payload.session_ttl_minutes
      : process.env.AGENT_HUB_SESSION_TTL_MINUTES;

  const decision = evaluateToolCall({
    toolName,
    command,
    model,
    cwd,
    sessionTokens,
    sessionStartedAt,
    sessionTtlMinutes,
    tier: typeof payload.tier === "string" ? payload.tier : undefined,
  });

  appendLog({
    ts: new Date().toISOString(),
    agent: "codex",
    hook: "PreToolUse",
    tool: toolName,
    cwd: cwd || process.cwd(),
    project_root: projectRoot,
    model: model || null,
    decision: decision.blocked ? "deny" : "allow",
    rule: decision.rule || null,
    reason: decision.reason || null,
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
  }
}

main();
