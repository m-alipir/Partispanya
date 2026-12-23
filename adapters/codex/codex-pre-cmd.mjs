// Codex PreToolUse hook adapter (zero-dependency Node ESM, <20ms).
// Logs every call (allow & deny) to AGENT_HUB_HOME or ~/.agent-hub/logs/hooks.jsonl.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { evaluateShellCommand } from "./guard-rules.mjs";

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

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) {
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString("utf8");
}

async function main() {
  const raw = await readStdin();
  if (!raw.trim()) return;

  let payload;
  try {
    payload = JSON.parse(raw);
  } catch {
    return;
  }

  const command = extractCommand(payload);
  if (!command) return;

  const cwd = typeof payload.cwd === "string" ? payload.cwd : process.cwd();
  const toolName =
    typeof payload.tool_name === "string"
      ? payload.tool_name
      : typeof payload.tool === "string"
        ? payload.tool
        : "unknown";

  const decision = evaluateShellCommand(command, { cwd });
  appendLog({
    ts: new Date().toISOString(),
    agent: "codex",
    tool: toolName,
    decision: decision.blocked ? "deny" : "allow",
    rule: decision.rule || null,
    reason: decision.reason || null,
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
