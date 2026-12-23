// Codex SessionStart hook adapter (zero-dependency Node ESM, <30ms).
// Reads .agent-hub/STATE.md + first ~18 lines of .agent-hub/arch.md and emits Smart Auto-Continue context once.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const ARCH_HEAD_LINES = 18;

function getHubHome() {
  return process.env.AGENT_HUB_HOME || path.join(os.homedir(), ".agent-hub");
}

function appendLog(entry) {
  try {
    const logPath = path.join(getHubHome(), "logs", "hooks.jsonl");
    fs.mkdirSync(path.dirname(logPath), { recursive: true });
    fs.appendFileSync(logPath, `${JSON.stringify(entry)}\n`, "utf8");
  } catch {
    // Logging must never break session start.
  }
}

function findProjectRoot(startDir) {
  let dir = path.resolve(startDir || process.cwd());
  for (let i = 0; i < 20; i++) {
    const hubDir = path.join(dir, ".agent-hub");
    if (fs.existsSync(hubDir) && fs.statSync(hubDir).isDirectory()) {
      return dir;
    }
    const parent = path.dirname(dir);
    if (parent === dir) break;
    dir = parent;
  }
  return path.resolve(startDir || process.cwd());
}

function readTextSafe(filePath, maxLines = 0) {
  try {
    if (!fs.existsSync(filePath)) return "";
    const text = fs.readFileSync(filePath, "utf8").trim();
    if (maxLines > 0) {
      return text.split(/\r?\n/).slice(0, maxLines).join("\n");
    }
    return text;
  } catch {
    return "";
  }
}

function readJsonSafe(filePath) {
  try {
    return JSON.parse(fs.readFileSync(filePath, "utf8"));
  } catch {
    return {};
  }
}

function buildAutoContinueDirective(state) {
  const cp = state.auto_checkpoint || {};
  const dirty =
    Boolean(cp.is_dirty) ||
    Boolean(cp.dirty) ||
    Boolean(typeof cp.git_status_short === "string" && cp.git_status_short.trim()) ||
    (Array.isArray(cp.git_status) && cp.git_status.length > 0);
  const rawTestStatus = cp.last_test_status || cp.last_test?.status || "";
  const testStatus = String(rawTestStatus).toLowerCase();
  const failedTest =
    testStatus.includes("fail") ||
    (typeof cp.last_test?.exit_code === "number" && cp.last_test.exit_code !== 0);

  if (dirty || failedTest) {
    const reasons = [];
    if (dirty) reasons.push("dirty git working tree");
    if (failedTest) reasons.push(`failed last test (${rawTestStatus || "non-zero exit"})`);
    return `Smart Auto-Continue: Detected ${reasons.join(" and ")}. Inspect and fix those first before starting new tasks.`;
  }

  const active = state.active_task
    ? typeof state.active_task === "string"
      ? state.active_task
      : JSON.stringify(state.active_task)
    : "";
  const firstQueue = Array.isArray(state.next_queue) && state.next_queue.length > 0
    ? typeof state.next_queue[0] === "string"
      ? state.next_queue[0]
      : JSON.stringify(state.next_queue[0])
    : "";
  const target = active || firstQueue;
  if (target) {
    return `Smart Auto-Continue: Working tree is clean. Start immediately on \`${target}\` without asking for confirmation.`;
  }
  return "Smart Auto-Continue: Working tree is clean and no queued task is recorded.";
}

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) {
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString("utf8");
}

async function main() {
  let payload = {};
  try {
    const raw = await readStdin();
    if (raw.trim()) payload = JSON.parse(raw);
  } catch {
    payload = {};
  }

  const cwd = typeof payload.cwd === "string" ? payload.cwd : process.cwd();
  const projectRoot = findProjectRoot(cwd);
  const hubDir = path.join(projectRoot, ".agent-hub");

  const stateMd = readTextSafe(path.join(hubDir, "STATE.md"));
  const archHead = readTextSafe(path.join(hubDir, "arch.md"), ARCH_HEAD_LINES);
  const stateJson = readJsonSafe(path.join(hubDir, "state.json"));
  const directive = buildAutoContinueDirective(stateJson);

  const sections = [];
  if (stateMd) sections.push(stateMd);
  if (archHead) sections.push(`## Arch Summary\n${archHead}`);
  sections.push(`## Directive\n${directive}`);
  const additionalContext = sections.join("\n\n");

  const out = {
    hookSpecificOutput: {
      hookEventName: "SessionStart",
      additionalContext,
    },
  };
  process.stdout.write(JSON.stringify(out));

  appendLog({
    ts: new Date().toISOString(),
    agent: "codex",
    hook: "SessionStart",
    decision: "allow",
    has_state_md: Boolean(stateMd),
    has_arch_md: Boolean(archHead),
    context_chars: additionalContext.length,
  });
}

main();
