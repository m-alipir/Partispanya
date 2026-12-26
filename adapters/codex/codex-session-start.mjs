// Codex SessionStart hook adapter (zero-dependency Node ESM, <30ms).
// Reads .agent-hub/STATE.md + first ~18 lines of .agent-hub/arch.md and emits Smart Auto-Continue context once.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const ARCH_HEAD_LINES = 18;
const RESUMABLE_STATUSES = new Set(["in_progress", "pending", "ready"]);
const TERMINAL_OR_PAUSED_STATUSES = new Set([
  "done",
  "completed",
  "cancelled",
  "blocked",
  "paused",
]);
const PASSIVE_BRIEF_INSTRUCTION =
  "Follow the user's current prompt first. Only resume the active task if the user asks to continue.";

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

function isHomeDir(dirPath) {
  const home = path.resolve(os.homedir());
  const target = path.resolve(dirPath);
  if (process.platform === "win32") {
    return target.toLowerCase() === home.toLowerCase();
  }
  return target === home;
}

function findProjectRoot(startDir) {
  let dir = path.resolve(startDir || process.cwd());
  for (let i = 0; i < 20; i++) {
    if (!isHomeDir(dir)) {
      const manifestPath = path.join(dir, ".agent-hub", "manifest.json");
      try {
        if (fs.existsSync(manifestPath) && fs.statSync(manifestPath).isFile()) {
          return dir;
        }
      } catch {
        // Ignore unreadable manifest path.
      }
    }
    const parent = path.dirname(dir);
    if (parent === dir) break;
    dir = parent;
  }
  return null;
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

function getSessionStartMode(manifest) {
  if (!manifest || typeof manifest !== "object") return "passive_brief";
  const top = String(manifest.session_start_mode || "").trim().toLowerCase();
  if (top === "auto_continue" || top === "passive_brief") return top;
  const pol = manifest.policy;
  if (pol && typeof pol === "object") {
    const nested = String(pol.session_start_mode || "").trim().toLowerCase();
    if (nested === "auto_continue" || nested === "passive_brief") return nested;
  }
  return "passive_brief";
}

function buildDirective(state, sessionStartMode) {
  const activeStatus =
    state.active_task && typeof state.active_task === "object"
      ? String(state.active_task.status || "").trim().toLowerCase()
      : "";
  const activeLabel = state.active_task
    ? typeof state.active_task === "string"
      ? state.active_task
      : JSON.stringify(state.active_task)
    : "";

  if (sessionStartMode !== "auto_continue") {
    const statusText = activeStatus || "idle";
    const taskPart = activeLabel ? `Active task: ${activeLabel} (status=${statusText}). ` : `No active task (status=${statusText}). `;
    return `Session Start Brief (passive_brief): ${taskPart}${PASSIVE_BRIEF_INSTRUCTION}`;
  }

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

  if (activeStatus && TERMINAL_OR_PAUSED_STATUSES.has(activeStatus)) {
    return `Smart Auto-Continue: Active task status is '${activeStatus}'. No automatic continuation triggered.`;
  }

  if (activeLabel && RESUMABLE_STATUSES.has(activeStatus)) {
    return `Smart Auto-Continue: Working tree is clean. Start immediately on \`${activeLabel}\` without asking for confirmation.`;
  }
  return "Smart Auto-Continue: Working tree is clean and no resumable active task is recorded.";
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

  let payload = {};
  try {
    const raw = await readStdin();
    if (raw.trim()) payload = JSON.parse(raw);
  } catch {
    payload = {};
  }

  const cwd = typeof payload.cwd === "string" ? payload.cwd : process.cwd();
  const projectRoot = findProjectRoot(cwd);
  if (!projectRoot) return;
  const hubDir = path.join(projectRoot, ".agent-hub");

  const stateMd = readTextSafe(path.join(hubDir, "STATE.md"));
  const archHead = readTextSafe(path.join(hubDir, "arch.md"), ARCH_HEAD_LINES);
  const stateJson = readJsonSafe(path.join(hubDir, "state.json"));
  const manifestJson = readJsonSafe(path.join(hubDir, "manifest.json"));
  const sessionStartMode = getSessionStartMode(manifestJson);
  const directive = buildDirective(stateJson, sessionStartMode);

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

  const model =
    (typeof payload.model === "string" && payload.model.trim()) ||
    (typeof payload.model_name === "string" && payload.model_name.trim()) ||
    (process.env.AGENT_HUB_ACTIVE_MODEL || process.env.CODEX_MODEL || "").trim();

  appendLog({
    ts: new Date().toISOString(),
    agent: "codex",
    hook: "SessionStart",
    project_root: projectRoot,
    model: model || null,
    decision: "allow",
    has_state_md: Boolean(stateMd),
    has_arch_md: Boolean(archHead),
    session_start_mode: sessionStartMode,
    context_chars: additionalContext.length,
    duration_ms: Date.now() - startMs,
  });
}

main();
