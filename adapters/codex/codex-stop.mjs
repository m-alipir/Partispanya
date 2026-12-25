// Codex Stop hook adapter (zero-dependency Node ESM, <50ms).
// Seals auto_checkpoint in .agent-hub/state.json and regenerates concise (<45 lines) .agent-hub/STATE.md.

import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const MAX_STATE_LINES = 44;
const MAX_LIST_ITEMS = 10;

function getHubHome() {
  return process.env.AGENT_HUB_HOME || path.join(os.homedir(), ".agent-hub");
}

function appendLog(entry) {
  try {
    const logPath = path.join(getHubHome(), "logs", "hooks.jsonl");
    fs.mkdirSync(path.dirname(logPath), { recursive: true });
    fs.appendFileSync(logPath, `${JSON.stringify(entry)}\n`, "utf8");
  } catch {
    // Logging must never fail the Stop hook.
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

function runGit(cwd, args) {
  try {
    return execFileSync("git", args, {
      cwd,
      encoding: "utf8",
      timeout: 2500,
      stdio: ["ignore", "pipe", "ignore"],
    }).trim();
  } catch {
    return "";
  }
}

function readLatestTelemetryStatus(projectRoot) {
  const candidates = [
    path.join(projectRoot, ".agent-hub", "telemetry.jsonl"),
    path.join(getHubHome(), "telemetry.jsonl"),
    path.join(getHubHome(), "logs", "telemetry.jsonl"),
  ];
  for (const file of candidates) {
    try {
      if (!fs.existsSync(file)) continue;
      const stat = fs.statSync(file);
      const readSize = Math.min(stat.size, 8192);
      const fd = fs.openSync(file, "r");
      const buf = Buffer.alloc(readSize);
      fs.readSync(fd, buf, 0, readSize, Math.max(0, stat.size - readSize));
      fs.closeSync(fd);
      const lines = buf.toString("utf8").split(/\r?\n/).filter(Boolean);
      for (let i = lines.length - 1; i >= 0; i--) {
        try {
          const rec = JSON.parse(lines[i]);
          const kind = String(rec.type || rec.event || rec.tool || "").toLowerCase();
          const cmd = String(rec.cmd || rec.command || "");
          if (
            kind.includes("test") ||
            kind.includes("exec") ||
            /\b(?:pytest|test|cargo|npm|vitest|jest)\b/i.test(cmd)
          ) {
            const exitCode =
              typeof rec.exit_code === "number"
                ? rec.exit_code
                : typeof rec.exitCode === "number"
                  ? rec.exitCode
                  : null;
            const status =
              rec.status ||
              (exitCode === 0 ? "passed" : exitCode !== null ? `failed(${exitCode})` : "unknown");
            return {
              status: String(status),
              exit_code: exitCode,
              cmd: cmd.slice(0, 120),
              ts: rec.ts || null,
            };
          }
        } catch {
          // Skip malformed telemetry line.
        }
      }
    } catch {
      // Ignore unreadable telemetry file.
    }
  }
  return { status: "unknown", exit_code: null, cmd: "", ts: null };
}

function readJson(filePath) {
  try {
    return JSON.parse(fs.readFileSync(filePath, "utf8"));
  } catch {
    return {};
  }
}

function renderStateMd(state) {
  const cp = state.auto_checkpoint || {};
  const locked = Array.isArray(state.locked_decisions) ? state.locked_decisions.slice(0, 6) : [];
  const lockedLines = locked.length > 0 ? locked.map((d) => `- ${d}`) : ["- (none)"];
  const statusShort = typeof cp.git_status_short === "string" && cp.git_status_short.trim()
    ? cp.git_status_short.trim().split(/\r?\n/).slice(0, 6).map((l) => `- \`${l}\``)
    : ["- clean"];
  const diffShort = typeof cp.git_diff_stat === "string" && cp.git_diff_stat.trim()
    ? cp.git_diff_stat.trim().split(/\r?\n/).slice(0, 4).map((l) => `- ${l}`)
    : ["- no unstaged diff"];
  const queue = Array.isArray(state.next_queue) ? state.next_queue.slice(0, 5) : [];
  const queueLines = queue.length > 0
    ? queue.map((item, idx) => `${idx + 1}. ${typeof item === "string" ? item : item?.title || JSON.stringify(item)}`)
    : ["- (empty)"];

  const at = state.active_task || {};
  const activeTask = typeof at === "string"
    ? at
    : `${at.id ? `[${at.id}] ` : ""}${at.title || "(none)"} (retry=${at.retry_count ?? 0}, status=${at.status || "idle"})`;

  const lines = [
    "# STATE (auto-generated)",
    `- Updated: ${cp.ts || new Date().toISOString()} | Branch: ${cp.git_branch || "unknown"} | Dirty: ${cp.is_dirty ? "yes" : "no"}`,
    `- Last Test/Exec: ${cp.last_test_status || "UNKNOWN"}${cp.last_test_summary ? ` (${cp.last_test_summary})` : ""}`,
    "## Locked Decisions",
    ...lockedLines,
    "## Active Task",
    `- ${activeTask}`,
    "## Next Queue",
    ...queueLines,
    "## Auto Checkpoint",
    ...statusShort,
    ...diffShort,
  ];
  return `${lines.slice(0, MAX_STATE_LINES).join("\n")}\n`;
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
  const stateJsonPath = path.join(hubDir, "state.json");
  const stateMdPath = path.join(hubDir, "STATE.md");

  const gitBranch = runGit(projectRoot, ["rev-parse", "--abbrev-ref", "HEAD"]) || "";
  const statusRaw = runGit(projectRoot, ["status", "--short"]);
  const diffStatRaw = runGit(projectRoot, ["diff", "--stat"]);
  const gitStatus = statusRaw ? statusRaw.split(/\r?\n/).filter(Boolean) : [];
  const gitDiffStat = diffStatRaw ? diffStatRaw.split(/\r?\n/).filter(Boolean) : [];
  const lastTest = readLatestTelemetryStatus(projectRoot);
  const normalizedTestStatus =
    lastTest.status === "passed"
      ? "PASS"
      : String(lastTest.status || "").startsWith("failed")
        ? "FAIL"
        : "UNKNOWN";
  const nowIso = new Date().toISOString();

  const state = readJson(stateJsonPath);
  const existingCp = state.auto_checkpoint && typeof state.auto_checkpoint === "object" ? state.auto_checkpoint : {};
  let lastOutcomeSig = typeof existingCp.last_outcome_sig === "string" ? existingCp.last_outcome_sig : "";

  try {
    const at = state.active_task && typeof state.active_task === "object" ? state.active_task : null;
    const title = at && typeof at.title === "string" ? at.title.trim() : "";
    const status = at ? String(at.status || "").toLowerCase() : "";
    const retries = at ? Math.max(0, Number(at.retry_count || 0)) : 0;
    const isCompletedPass = (status === "done" || status === "completed") && normalizedTestStatus === "PASS";
    const isEscalated = retries >= 2;
    if (title && (isCompletedPass || isEscalated)) {
      const sig = `${at.id || ""}|${title}|${status}|${retries}|${normalizedTestStatus}`;
      if (sig !== lastOutcomeSig) {
        const outcomePath = path.join(getHubHome(), "logs", "outcomes.jsonl");
        fs.mkdirSync(path.dirname(outcomePath), { recursive: true });
        const rec = {
          ts: nowIso,
          prompt: title,
          predicted_category: "",
          chosen_role: isEscalated ? "expert" : "worker",
          retry_count: retries,
          file_count: Array.isArray(at.target_files) ? at.target_files.length : 0,
          tier: "medium",
          test_status: normalizedTestStatus,
          resolved_category: isEscalated ? "architectural" : null,
          resolved_delegate: isEscalated ? true : null,
          explicit: false,
          source: "codex-stop",
        };
        fs.appendFileSync(outcomePath, `${JSON.stringify(rec)}\n`, "utf8");
        lastOutcomeSig = sig;
      }
    }
  } catch {
    // Outcome logging must never break the Stop hook.
  }

  state.auto_checkpoint = {
    ts: nowIso,
    git_branch: gitBranch,
    git_status_short: gitStatus.slice(0, 20).join("\n"),
    git_diff_stat: gitDiffStat.slice(0, 12).join("\n"),
    is_dirty: gitStatus.length > 0,
    last_test_status: normalizedTestStatus,
    last_test_summary: lastTest.cmd || "",
    session_warning: existingCp.session_warning || "",
    last_outcome_sig: lastOutcomeSig,
    source: "codex-stop",
  };

  try {
    fs.mkdirSync(hubDir, { recursive: true });
    fs.writeFileSync(stateJsonPath, `${JSON.stringify(state, null, 2)}\n`, "utf8");
    fs.writeFileSync(stateMdPath, renderStateMd(state), "utf8");
  } catch {
    // Do not crash stop hook if project directory is read-only.
  }

  appendLog({
    ts: nowIso,
    agent: "codex",
    hook: "Stop",
    decision: "allow",
    dirty: gitStatus.length > 0,
    last_test_status: lastTest.status,
    state_md: fs.existsSync(stateMdPath),
  });
}

main();
