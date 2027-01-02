// Codex Stop hook adapter (zero-dependency Node ESM, <50ms).
// Seals auto_checkpoint in .agent-hub/state.json and regenerates concise (<45 lines) .agent-hub/STATE.md.

import { execFileSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  CONTEXT_PROFILES,
  readCodexRolloutMeta,
  resolveQuotaLimits,
} from "./guard-rules.mjs";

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

function detectWorktreeInfo(cwd) {
  const resolved = path.resolve(cwd || process.cwd());
  const match = resolved.match(/^(.*?)[\\/]\.worktrees[\\/]([^\\/]+)(?:[\\/]|$)/);
  if (!match) return null;
  const mainRoot = match[1];
  const taskId = match[2];
  if (!mainRoot || !taskId || isHomeDir(mainRoot)) return null;
  const manifestPath = path.join(mainRoot, ".agent-hub", "manifest.json");
  try {
    if (fs.existsSync(manifestPath) && fs.statSync(manifestPath).isFile()) {
      return { mainRoot, taskId, worktreeDir: resolved };
    }
  } catch {
    // Ignore unreadable manifest path.
  }
  return null;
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

function normalizeRoot(dirPath) {
  if (!dirPath) return "";
  const resolved = path.resolve(String(dirPath)).replace(/[\\/]+$/, "");
  return process.platform === "win32" ? resolved.toLowerCase() : resolved;
}

function readLatestTelemetryStatus(projectRoot) {
  const localFile = path.join(projectRoot, ".agent-hub", "telemetry.jsonl");
  const targetNorm = normalizeRoot(projectRoot);
  const candidates = [
    { file: localFile, requireRoot: false },
    { file: path.join(getHubHome(), "telemetry.jsonl"), requireRoot: true },
    { file: path.join(getHubHome(), "logs", "telemetry.jsonl"), requireRoot: true },
  ];
  for (const { file, requireRoot } of candidates) {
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
          const recRoot = rec.project_root ? normalizeRoot(rec.project_root) : "";
          if (requireRoot && (!recRoot || recRoot !== targetNorm)) continue;
          if (!requireRoot && recRoot && recRoot !== targetNorm) continue;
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
              head_sha: rec.head_sha || rec.commit || null,
              raw_ref: rec.raw_ref || rec.ref_id || null,
              output_sha256: rec.output_sha256 || null,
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
  return {
    status: "unknown",
    exit_code: null,
    cmd: "",
    ts: null,
    head_sha: null,
    raw_ref: null,
    output_sha256: null,
  };
}

const TEST_PATH_RE =
  /(?:^|\/)(?:tests?|__tests__|specs?)\/|(?:^|\/)(?:test_[^/]+|[^/]+(?:_test|\.test|\.spec))\.[^/.]+$/i;

function normalizeRelPath(p) {
  return String(p || "")
    .replace(/\\/g, "/")
    .replace(/^\.\/+/, "")
    .replace(/^\/+/, "")
    .replace(/\/+/g, "/")
    .trim();
}

function parseGitStatusEntries(statusLines) {
  const entries = [];
  for (const rawLine of statusLines || []) {
    if (!rawLine || rawLine.length < 3) continue;
    const code = rawLine.slice(0, 2);
    let filePart = rawLine.slice(2).trim();
    if (!filePart) continue;
    if (filePart.includes(" -> ")) {
      filePart = filePart.split(" -> ").pop().trim();
    }
    const rel = normalizeRelPath(filePart.replace(/^"|"$/g, ""));
    if (!rel) continue;
    entries.push({ code, path: rel });
  }
  return entries;
}

function isPathCoveredByTargets(relPath, targetFiles) {
  const norm = normalizeRelPath(relPath).toLowerCase();
  for (const rawTarget of targetFiles || []) {
    const t = normalizeRelPath(rawTarget).toLowerCase().replace(/\/+$/, "");
    if (!t) continue;
    if (norm === t || norm.startsWith(`${t}/`)) return true;
  }
  return false;
}

function detectTestFileChanges(statusEntries, targetFiles) {
  const modifiedTestFiles = [];
  const modifiedExistingTestFiles = [];
  for (const entry of statusEntries || []) {
    if (!TEST_PATH_RE.test(entry.path)) continue;
    modifiedTestFiles.push(entry.path);
    const code = String(entry.code || "");
    const isNewOnly = code === "??" || code === "A " || code === " A";
    if (!isNewOnly) {
      modifiedExistingTestFiles.push(entry.path);
    }
  }
  const hasScopedTargets = Array.isArray(targetFiles) && targetFiles.length > 0;
  const unexpectedExistingTestFiles = hasScopedTargets
    ? modifiedExistingTestFiles.filter((p) => !isPathCoveredByTargets(p, targetFiles))
    : [];
  return {
    modifiedTestFiles,
    modifiedExistingTestFiles,
    unexpectedExistingTestFiles,
    testTamperRisk: unexpectedExistingTestFiles.length > 0,
  };
}

function computeLessonFingerprint(text) {
  const tokens = String(text || "")
    .toLowerCase()
    .split(/[^a-z0-9ğüşöçı]+/i)
    .filter((t) => t.length > 1)
    .slice(0, 16);
  const canonical = tokens.join(" ");
  return crypto.createHash("sha1").update(canonical, "utf8").digest("hex").slice(0, 12);
}

function cleanLessonText(value, maxLen = 260) {
  const single = String(value || "").replace(/\s+/g, " ").trim();
  if (single.length > maxLen) {
    return `${single.slice(0, maxLen - 3).trimEnd()}...`;
  }
  return single;
}

function normalizeLessonList(items, limit = 6) {
  const out = [];
  const seen = new Set();
  for (const raw of items || []) {
    const val = cleanLessonText(String(raw || "").replace(/\\/g, "/"), 96);
    const low = val.toLowerCase();
    if (val && !seen.has(low)) {
      seen.add(low);
      out.push(val);
      if (out.length >= limit) break;
    }
  }
  return out;
}

function readJson(filePath) {
  try {
    return JSON.parse(fs.readFileSync(filePath, "utf8"));
  } catch {
    return {};
  }
}

const PLACEHOLDER_VALUES = new Set(["", "(none)", "none", "(empty)", "empty", "(idle)", "idle", "-"]);
const TASK_SM_RE = /^Task:\s*(?:`([^`]*)`\s*)?(.*?)(?:\s*\[([^\]]+)\])?(?:\s*\(retry=(\d+)\))?$/i;
const TASK_ADAPTER_RE = /^(?:\[([^\]]+)\]\s*)?(.*?)(?:\s*\(retry=(\d+),\s*status=([^)]+)\))?$/i;
const LIST_PREFIX_RE = /^(?:[-*+]|\d+\.)\s+/;

function stripListPrefix(line) {
  return String(line || "").trim().replace(LIST_PREFIX_RE, "").trim();
}

function isPlaceholder(val) {
  return PLACEHOLDER_VALUES.has(String(val || "").trim().toLowerCase());
}

function isActiveTaskIdle(at) {
  if (!at) return true;
  if (typeof at === "string") return isPlaceholder(at);
  if (typeof at === "object") {
    return isPlaceholder(at.title);
  }
  return true;
}

function parseStateMdSections(mdText) {
  const sections = {};
  let current = null;
  for (const rawLine of String(mdText || "").split(/\r?\n/)) {
    const stripped = rawLine.trim();
    if (stripped.startsWith("## ")) {
      const heading = stripped.slice(3).trim().toLowerCase();
      if (heading === "locked decisions" || heading === "active task" || heading === "next queue") {
        current = heading;
        if (!sections[current]) sections[current] = [];
      } else {
        current = null;
      }
      continue;
    }
    if (current && stripped) {
      sections[current].push(stripped);
    }
  }

  const parsed = {};

  if (sections["locked decisions"]) {
    const decisions = sections["locked decisions"]
      .map(stripListPrefix)
      .filter((item) => !isPlaceholder(item));
    if (decisions.length > 0) {
      parsed.locked_decisions = decisions.slice(0, 10);
    }
  }

  if (sections["next queue"]) {
    const queue = sections["next queue"]
      .map(stripListPrefix)
      .filter((item) => !isPlaceholder(item));
    if (queue.length > 0) {
      parsed.next_queue = queue;
    }
  }

  if (sections["active task"]) {
    let taskId = "";
    let title = "";
    let status = "";
    let retryCount = 0;
    let targetFiles = [];
    let excludePaths = [];
    let acceptanceCriteria = [];

    for (const rawLn of sections["active task"]) {
      const item = stripListPrefix(rawLn);
      if (!item || isPlaceholder(item)) continue;
      const low = item.toLowerCase();
      if (low.startsWith("target:")) {
        const rawTargets = item.slice(7).trim();
        if (!isPlaceholder(rawTargets)) {
          targetFiles = rawTargets.split(",").map((t) => t.trim()).filter((t) => t && !isPlaceholder(t));
        }
        continue;
      }
      if (low.startsWith("skip:")) {
        const rawSkips = item.slice(5).trim();
        if (!isPlaceholder(rawSkips)) {
          excludePaths = rawSkips.split(",").map((t) => t.trim()).filter((t) => t && !isPlaceholder(t));
        }
        continue;
      }
      if (low.startsWith("accept:")) {
        const rawAccept = item.slice(7).trim();
        if (!isPlaceholder(rawAccept)) {
          acceptanceCriteria = rawAccept.split(";").map((a) => a.trim()).filter((a) => a && !isPlaceholder(a));
        }
        continue;
      }
      if (title) continue;
      const mSm = item.match(TASK_SM_RE);
      if (mSm && low.startsWith("task:")) {
        const rawId = (mSm[1] || "").trim();
        taskId = rawId === "-" ? "" : rawId;
        title = (mSm[2] || "").trim();
        status = (mSm[3] || "").trim();
        retryCount = mSm[4] ? Number.parseInt(mSm[4], 10) : 0;
        continue;
      }
      const mAd = item.match(TASK_ADAPTER_RE);
      if (mAd && mAd[4]) {
        taskId = (mAd[1] || "").trim();
        title = (mAd[2] || "").trim();
        retryCount = mAd[3] ? Number.parseInt(mAd[3], 10) : 0;
        status = (mAd[4] || "").trim();
        continue;
      }
      title = item;
    }

    if (!isPlaceholder(title)) {
      const atObj = {
        id: taskId,
        title,
        retry_count: Number.isFinite(retryCount) ? retryCount : 0,
        status: status || "in_progress",
      };
      if (targetFiles.length > 0) atObj.target_files = targetFiles;
      if (excludePaths.length > 0) atObj.exclude_paths = excludePaths;
      if (acceptanceCriteria.length > 0) atObj.acceptance_criteria = acceptanceCriteria;
      parsed.active_task = atObj;
    }
  }

  return parsed;
}

function mergeManualStateMd(state, stateJsonPath, stateMdPath) {
  let mdText = "";
  try {
    if (!fs.existsSync(stateMdPath) || !fs.statSync(stateMdPath).isFile()) return false;
    mdText = fs.readFileSync(stateMdPath, "utf8");
  } catch {
    return false;
  }
  if (!mdText.trim()) return false;
  const parsed = parseStateMdSections(mdText);
  if (Object.keys(parsed).length === 0) return false;

  let mdIsNewer = false;
  try {
    const mdMtime = fs.statSync(stateMdPath).mtimeMs;
    const jsonExists = fs.existsSync(stateJsonPath);
    const jsonMtime = jsonExists ? fs.statSync(stateJsonPath).mtimeMs : -1;
    mdIsNewer = !jsonExists || mdMtime > jsonMtime;
  } catch {
    mdIsNewer = false;
  }

  let updated = false;
  if (parsed.locked_decisions) {
    const hasExisting = Array.isArray(state.locked_decisions) && state.locked_decisions.length > 0;
    if (mdIsNewer || !hasExisting) {
      state.locked_decisions = parsed.locked_decisions;
      updated = true;
    }
  }
  if (parsed.next_queue) {
    const hasExisting = Array.isArray(state.next_queue) && state.next_queue.length > 0;
    if (mdIsNewer || !hasExisting) {
      state.next_queue = parsed.next_queue;
      updated = true;
    }
  }
  if (parsed.active_task) {
    if (mdIsNewer || isActiveTaskIdle(state.active_task)) {
      const existingAt = state.active_task && typeof state.active_task === "object" ? state.active_task : {};
      state.active_task = { ...existingAt, ...parsed.active_task };
      updated = true;
    }
  }
  return updated;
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
  const skipList =
    at && typeof at === "object" && Array.isArray(at.exclude_paths) && at.exclude_paths.length > 0
      ? at.exclude_paths.slice(0, 5).join(", ")
      : "";
  const staleWarning = typeof cp.stale_ledger_warning === "string" ? cp.stale_ledger_warning.trim() : "";
  const sessionWarn = typeof cp.session_warning === "string" ? cp.session_warning.trim() : "";

  const lines = [
    "# STATE (auto-generated)",
    `- Updated: ${cp.ts || new Date().toISOString()} | Branch: ${cp.git_branch || "unknown"} | Dirty: ${cp.is_dirty ? "yes" : "no"}`,
    `- Last Test/Exec: ${cp.last_test_status || "UNKNOWN"}${cp.last_test_summary ? ` (${cp.last_test_summary})` : ""}`,
    "## Locked Decisions",
    ...lockedLines,
    "## Active Task",
    `- ${activeTask}`,
  ];
  if (skipList) {
    lines.push(`- Skip: ${skipList}`);
  }
  lines.push(
    "## Next Queue",
    ...queueLines,
    "## Auto Checkpoint",
    ...statusShort,
    ...diffShort,
  );
  if (staleWarning) {
    lines.push(`- Warning: ${staleWarning}`);
  }
  if (sessionWarn && sessionWarn !== staleWarning) {
    lines.push(`- Warning: ${sessionWarn}`);
  }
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
  const worktreeInfo = detectWorktreeInfo(cwd);
  if (worktreeInfo) {
    const nowIso = new Date().toISOString();
    const gitBranch = runGit(worktreeInfo.worktreeDir, ["rev-parse", "--abbrev-ref", "HEAD"]) || "";
    const statusRaw = runGit(worktreeInfo.worktreeDir, ["status", "--short"]);
    const diffStatRaw = runGit(worktreeInfo.worktreeDir, ["diff", "--stat"]);
    const gitStatus = statusRaw ? statusRaw.split(/\r?\n/).filter(Boolean) : [];
    const gitDiffStat = diffStatRaw ? diffStatRaw.split(/\r?\n/).filter(Boolean) : [];
    const lastTest = readLatestTelemetryStatus(worktreeInfo.worktreeDir);
    const normalizedTestStatus =
      lastTest.status === "passed"
        ? "PASS"
        : String(lastTest.status || "").startsWith("failed")
          ? "FAIL"
          : "UNKNOWN";

    const workersDir = path.join(worktreeInfo.mainRoot, ".agent-hub", "workers");
    const workerStatePath = path.join(workersDir, `${worktreeInfo.taskId}.json`);
    const workerState = {
      task_id: worktreeInfo.taskId,
      worktree_dir: worktreeInfo.worktreeDir,
      auto_checkpoint: {
        ts: nowIso,
        git_branch: gitBranch,
        git_status_short: gitStatus.slice(0, 20).join("\n"),
        git_diff_stat: gitDiffStat.slice(0, 12).join("\n"),
        is_dirty: gitStatus.length > 0,
        last_test_status: normalizedTestStatus,
        last_test_summary: lastTest.cmd || "",
        source: "codex-stop",
      },
    };
    try {
      fs.mkdirSync(workersDir, { recursive: true });
      fs.writeFileSync(workerStatePath, `${JSON.stringify(workerState, null, 2)}\n`, "utf8");
    } catch {
      // Do not crash stop hook if project directory is read-only.
    }

    appendLog({
      ts: nowIso,
      agent: "codex",
      hook: "Stop",
      project_root: worktreeInfo.mainRoot,
      decision: "allow",
      worktree: worktreeInfo.taskId,
      dirty: gitStatus.length > 0,
      last_test_status: lastTest.status,
      worker_state: fs.existsSync(workerStatePath),
      duration_ms: Date.now() - startMs,
    });
    return;
  }

  const projectRoot = findProjectRoot(cwd);
  if (!projectRoot) return;
  const hubDir = path.join(projectRoot, ".agent-hub");
  const stateJsonPath = path.join(hubDir, "state.json");
  const stateMdPath = path.join(hubDir, "STATE.md");

  const gitBranch = runGit(projectRoot, ["rev-parse", "--abbrev-ref", "HEAD"]) || "";
  const headSha = runGit(projectRoot, ["rev-parse", "HEAD"]) || "";
  const statusRaw = runGit(projectRoot, ["status", "--short"]);
  const diffStatRaw = runGit(projectRoot, ["diff", "--stat"]);
  const gitStatus = statusRaw ? statusRaw.split(/\r?\n/).filter(Boolean) : [];
  const changedFiles = gitStatus
    .map((line) => line.replace(/^[A-Z? ]{1,2}\s+/, "").trim())
    .filter(Boolean);
  const gitDiffStat = diffStatRaw ? diffStatRaw.split(/\r?\n/).filter(Boolean) : [];
  const lastTest = readLatestTelemetryStatus(projectRoot);
  const normalizedTestStatus =
    lastTest.status === "passed"
      ? "PASS"
      : String(lastTest.status || "").startsWith("failed")
        ? "FAIL"
        : "UNKNOWN";
  const isDirty = gitStatus.length > 0;
  const testMatchesHead =
    !lastTest.head_sha ||
    !headSha ||
    headSha === lastTest.head_sha ||
    headSha.startsWith(lastTest.head_sha) ||
    lastTest.head_sha.startsWith(headSha);
  const hasPassingTestOnHead = normalizedTestStatus === "PASS" && testMatchesHead;
  const nowIso = new Date().toISOString();

  const state = readJson(stateJsonPath);
  mergeManualStateMd(state, stateJsonPath, stateMdPath);
  const existingCp = state.auto_checkpoint && typeof state.auto_checkpoint === "object" ? state.auto_checkpoint : {};
  let lastOutcomeSig = typeof existingCp.last_outcome_sig === "string" ? existingCp.last_outcome_sig : "";
  let lastLessonSig = typeof existingCp.last_lesson_sig === "string" ? existingCp.last_lesson_sig : "";
  const prevTestStatus = String(existingCp.last_test_status || "").trim().toUpperCase();
  const prevStopBounceCount = Number.isFinite(Number(state.stop_bounce_count))
    ? Math.max(0, Math.floor(Number(state.stop_bounce_count)))
    : 0;
  const staleLedgerWarning =
    isDirty && isActiveTaskIdle(state.active_task)
      ? "Dirty working tree with empty/idle active_task: update .agent-hub/STATE.md (and handoff docs) before closing."
      : "";

  // Single-bounce evidence gate
  const rawTaskId =
    state.active_task && typeof state.active_task === "object" && state.active_task.id
      ? String(state.active_task.id).trim()
      : "default";
  const safeTaskId = rawTaskId.replace(/[^a-zA-Z0-9._-]+/g, "_") || "default";
  let stopBounceCount = Number.isFinite(Number(state.stop_bounce_count))
    ? Math.max(0, Math.floor(Number(state.stop_bounce_count)))
    : 0;
  let needsHumanReview = Boolean(state.needs_human_review);
  let sessionWarning = existingCp.session_warning || "";
  let stopDecision = "allow";
  let bouncePayload = null;
  let evidenceToWrite = null;

  const statusEntries = parseGitStatusEntries(gitStatus);
  const targetFiles =
    state.active_task && Array.isArray(state.active_task.target_files)
      ? state.active_task.target_files
      : [];
  const testIntegrity = detectTestFileChanges(statusEntries, targetFiles);

  let verifierNotice = "";
  if (hasPassingTestOnHead) {
    stopBounceCount = 0;
    needsHumanReview = testIntegrity.testTamperRisk;
    if (testIntegrity.testTamperRisk) {
      verifierNotice =
        `Verifier integrity notice: existing test file(s) modified outside active_task.target_files (${testIntegrity.unexpectedExistingTestFiles.slice(0, 4).join(", ")}). Human review recommended.`;
      sessionWarning = verifierNotice;
    }
    evidenceToWrite = {
      task_id: rawTaskId,
      ts: nowIso,
      branch: gitBranch,
      head_sha: headSha,
      changed_files: changedFiles,
      last_test_status: normalizedTestStatus,
      raw_ref: lastTest.raw_ref || null,
      output_sha256: lastTest.output_sha256 || null,
      test_files_modified: testIntegrity.modifiedTestFiles.length > 0,
      modified_test_files: testIntegrity.modifiedTestFiles,
      unexpected_test_files: testIntegrity.unexpectedExistingTestFiles,
      test_tamper_risk: testIntegrity.testTamperRisk,
      stop_bounce_count: stopBounceCount,
      needs_human_review: needsHumanReview,
    };
  } else if (isDirty) {
    if (stopBounceCount === 0) {
      stopBounceCount = 1;
      needsHumanReview = false;
      stopDecision = "bounce";
      const warning = `Single-bounce verification gate: working tree is dirty with no passing test on HEAD (${headSha.slice(0, 7) || "unknown"}, last_test_status=${normalizedTestStatus}). Run verification tests before stopping.`;
      sessionWarning = warning;
      bouncePayload = {
        decision: "block",
        reason: warning,
      };
    } else {
      needsHumanReview = true;
      stopDecision = "allow";
      evidenceToWrite = {
        task_id: rawTaskId,
        ts: nowIso,
        branch: gitBranch,
        head_sha: headSha,
        changed_files: changedFiles,
        last_test_status: normalizedTestStatus,
        raw_ref: lastTest.raw_ref || null,
        output_sha256: lastTest.output_sha256 || null,
        test_files_modified: testIntegrity.modifiedTestFiles.length > 0,
        modified_test_files: testIntegrity.modifiedTestFiles,
        unexpected_test_files: testIntegrity.unexpectedExistingTestFiles,
        test_tamper_risk: testIntegrity.testTamperRisk,
        stop_bounce_count: stopBounceCount,
        needs_human_review: true,
      };
    }
  }

  state.stop_bounce_count = stopBounceCount;
  state.needs_human_review = needsHumanReview;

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

  const sessionId =
    (typeof payload.session_id === "string" && payload.session_id.trim()) ||
    (typeof payload.sessionId === "string" && payload.sessionId.trim()) ||
    process.env.CODEX_SESSION_ID ||
    "";
  const rolloutMeta = readCodexRolloutMeta({ cwd: projectRoot, sessionId });
  const manifest = readJson(path.join(hubDir, "manifest.json"));
  const activeModel = (
    (typeof payload.model === "string" && payload.model.trim()) ||
    (typeof payload.model_name === "string" && payload.model_name.trim()) ||
    process.env.AGENT_HUB_ACTIVE_MODEL ||
    process.env.CODEX_MODEL ||
    rolloutMeta.model ||
    ""
  ).trim();
  const tierRaw = String(manifest?.tier || "medium").toLowerCase();
  const { modelTier, softThreshold: softLimit, hardThreshold: hardLimit } = resolveQuotaLimits(
    { model: activeModel, tier: tierRaw },
    { projectRoot, data: manifest }
  );
  const sessionTokens = rolloutMeta.sessionTokens;
  const compactionMode = (
    String(process.env.AGENT_HUB_COMPACTION_MODE || manifest?.compaction_mode || "")
      .trim()
      .toLowerCase() || "native_first"
  );
  if (typeof sessionTokens === "number" && !sessionWarning) {
    if (compactionMode === "native_first") {
      const profileKey = String(manifest?.context_profile || manifest?.preset || "balanced")
        .trim()
        .toLowerCase();
      const customTarget = Number(manifest?.auto_compact_token_limit || manifest?.context_target_tokens || 0);
      const targetTokens =
        Number.isFinite(customTarget) && customTarget > 0
          ? customTarget
          : CONTEXT_PROFILES[profileKey] ?? CONTEXT_PROFILES.balanced;
      const checkpointThreshold = Math.round(targetTokens * 0.85);
      const safetyHard = Number(manifest?.safety_hard_limit || 0);
      if (Number.isFinite(safetyHard) && safetyHard > 0 && sessionTokens >= safetyHard) {
        sessionWarning = `marathon-quota-guard: session tokens (${sessionTokens}/${safetyHard}) reached safety hard limit in native_first compaction mode. Update .agent-hub/STATE.md and compact or start a new chat.`;
      } else if (sessionTokens >= checkpointThreshold) {
        sessionWarning = `marathon-quota-guard warning: session tokens (${sessionTokens}) approaching native auto-compaction target (${targetTokens}, profile '${profileKey}'). Update .agent-hub/STATE.md so durable state survives compaction.`;
      }
    } else if (hardLimit !== null && sessionTokens >= hardLimit) {
      sessionWarning = `marathon-quota-guard: session tokens (${sessionTokens}) >= hard limit (${hardLimit}). Write a 10-line handoff to .agent-hub/STATE.md and open a new chat.`;
    } else if (sessionTokens >= softLimit) {
      const hardLabel = hardLimit !== null ? String(hardLimit) : "unlimited";
      sessionWarning = `marathon-quota-guard warning: session tokens (${sessionTokens}) >= soft threshold (${softLimit}/${hardLabel}). Prepare to switch to a new chat.`;
    }
  }

  const atForCompaction = state.active_task && typeof state.active_task === "object" ? state.active_task : null;
  const taskStatus = atForCompaction ? String(atForCompaction.status || "").trim().toLowerCase() : "";
  const isTaskCompleted = taskStatus === "done" || taskStatus === "completed";
  let compactionSuggestion = "";
  if (modelTier === "heavy" && isTaskCompleted && !bouncePayload) {
    compactionSuggestion =
      `Task-boundary compaction suggested (heavy model '${activeModel}'): ` +
      "update .agent-hub/STATE.md and run `/compact` or open a new chat before the next task.";
    if (!sessionWarning) {
      sessionWarning = compactionSuggestion;
    }
  }

  if (bouncePayload && staleLedgerWarning) {
    bouncePayload.reason = `${bouncePayload.reason} ${staleLedgerWarning}`;
    sessionWarning = bouncePayload.reason;
  }

  try {
    const at = state.active_task && typeof state.active_task === "object" ? state.active_task : null;
    const rawTitle = at && typeof at.title === "string" ? at.title.trim() : "";
    const title = isPlaceholder(rawTitle) ? "" : rawTitle;
    const taskIdLabel = at && typeof at.id === "string" ? at.id.trim() : "";
    const status = at ? String(at.status || "").trim().toLowerCase() : "";
    const retries = at ? Math.max(0, Number(at.retry_count || 0)) : 0;
    const isCompletedPass = (status === "done" || status === "completed") && normalizedTestStatus === "PASS";

    const isFailToPass = prevTestStatus === "FAIL" && normalizedTestStatus === "PASS";
    const isRetryLearning = retries >= 1 && (isCompletedPass || retries >= 2);
    const isBouncePass = prevStopBounceCount >= 1 && normalizedTestStatus === "PASS";

    if (isFailToPass || isRetryLearning || isBouncePass) {
      const lessonSig = `${taskIdLabel}|${title}|${status}|${retries}|${normalizedTestStatus}|${headSha.slice(0, 12)}`;
      if (lessonSig !== lastLessonSig) {
        const rawPaths =
          at && Array.isArray(at.target_files) && at.target_files.length > 0
            ? at.target_files.map((p) => normalizeRelPath(p))
            : changedFiles.map((p) => normalizeRelPath(p));
        const paths = normalizeLessonList(rawPaths, 6);

        const tags = ["auto-capture"];
        const signalReasons = [];
        if (isFailToPass) {
          tags.push("fail-to-pass");
          signalReasons.push("Test failure resolved (FAIL->PASS)");
        }
        if (isBouncePass) {
          tags.push("bounce-fix");
          signalReasons.push("Verification gate bounce resolved with passing tests");
        }
        if (isRetryLearning) {
          tags.push("retry");
          signalReasons.push(
            retries >= 2
              ? `Task required escalation after retry=${retries}`
              : `Task completed after retry=${retries}`
          );
        }

        const taskPrefix = title ? `${taskIdLabel ? `[${taskIdLabel}] ` : ""}${title}: ` : "";
        const cmdSuffix = lastTest.cmd ? ` (${lastTest.cmd})` : "";
        const pathSuffix = !title && paths.length > 0 ? ` [${paths.slice(0, 3).join(", ")}]` : "";
        const lessonText = cleanLessonText(`${taskPrefix}${signalReasons.join("; ")}${pathSuffix}${cmdSuffix}`, 260);

        if (lessonText.length >= 12) {
          const actionText = cleanLessonText(
            title || lastTest.cmd || "codex-stop verification",
            160
          );
          const evidenceParts = [`test=${normalizedTestStatus}`];
          if (lastTest.cmd) evidenceParts.push(`cmd=${lastTest.cmd}`);
          if (headSha) evidenceParts.push(`sha=${headSha.slice(0, 7)}`);
          if (retries > 0) evidenceParts.push(`retry=${retries}`);
          if (prevStopBounceCount > 0) evidenceParts.push(`bounce=${prevStopBounceCount}`);
          const evidenceText = cleanLessonText(evidenceParts.join(" | "), 160);
          const outcomeVal =
            normalizedTestStatus === "PASS"
              ? "worked"
              : retries >= 2 && normalizedTestStatus === "FAIL"
                ? "failed"
                : "partial";
          const priority = retries >= 2 || isFailToPass ? 2 : 1;

          const candidate = {
            id: `lsn_${crypto.randomBytes(5).toString("hex")}`,
            ts: nowIso,
            agent: "codex-stop",
            model: cleanLessonText(activeModel, 64),
            scope: "project",
            paths,
            tags: normalizeLessonList(tags, 6),
            action: actionText,
            outcome: outcomeVal,
            lesson: lessonText,
            evidence: evidenceText,
            priority,
            fingerprint: computeLessonFingerprint(lessonText),
          };

          const lessonsInboxPath = path.join(hubDir, "lessons-inbox.jsonl");
          fs.mkdirSync(hubDir, { recursive: true });
          fs.appendFileSync(lessonsInboxPath, `${JSON.stringify(candidate)}\n`, "utf8");
          lastLessonSig = lessonSig;
        }
      }
    }
  } catch {
    // Automatic lesson capture must never break the Stop hook.
  }

  state.auto_checkpoint = {
    ts: nowIso,
    git_branch: gitBranch,
    head_sha: headSha,
    git_status_short: gitStatus.slice(0, 20).join("\n"),
    git_diff_stat: gitDiffStat.slice(0, 12).join("\n"),
    is_dirty: isDirty,
    last_test_status: normalizedTestStatus,
    last_test_summary: lastTest.cmd || "",
    session_tokens: sessionTokens,
    session_warning: sessionWarning,
    stale_ledger_warning: staleLedgerWarning,
    last_outcome_sig: lastOutcomeSig,
    last_lesson_sig: lastLessonSig,
    source: "codex-stop",
  };

  try {
    fs.mkdirSync(hubDir, { recursive: true });
    fs.writeFileSync(stateJsonPath, `${JSON.stringify(state, null, 2)}\n`, "utf8");
    fs.writeFileSync(stateMdPath, renderStateMd(state), "utf8");
    if (evidenceToWrite) {
      const evidenceDir = path.join(hubDir, "evidence");
      fs.mkdirSync(evidenceDir, { recursive: true });
      const evidencePath = path.join(evidenceDir, `${safeTaskId}.json`);
      fs.writeFileSync(evidencePath, `${JSON.stringify(evidenceToWrite, null, 2)}\n`, "utf8");
    }
  } catch {
    // Do not crash stop hook if project directory is read-only.
  }

  const allowMessages = [staleLedgerWarning, verifierNotice, compactionSuggestion].filter(Boolean);
  if (bouncePayload) {
    process.stdout.write(`${JSON.stringify(bouncePayload)}\n`);
  } else if (allowMessages.length > 0) {
    process.stdout.write(
      `${JSON.stringify({ systemMessage: allowMessages.join(" ") })}\n`
    );
  }

  appendLog({
    ts: nowIso,
    agent: "codex",
    hook: "Stop",
    project_root: projectRoot,
    decision: stopDecision,
    dirty: isDirty,
    last_test_status: lastTest.status,
    stop_bounce_count: stopBounceCount,
    needs_human_review: needsHumanReview,
    stale_ledger_warning: Boolean(staleLedgerWarning),
    state_md: fs.existsSync(stateMdPath),
    duration_ms: Date.now() - startMs,
  });
}

main();
