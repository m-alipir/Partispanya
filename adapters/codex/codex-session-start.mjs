// Codex SessionStart hook adapter (zero-dependency Node ESM, <30ms).
// Reads .agent-hub/STATE.md + first ~18 lines of .agent-hub/arch.md and emits Smart Auto-Continue context once.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const ARCH_HEAD_LINES = 18;
const PARTISPANYA_VERSION = "0.4.2";
const DRIFT_CHECK_TTL_SECONDS = 24 * 60 * 60;
const SOURCE_EXTENSIONS = new Set([
  ".py",
  ".ts",
  ".tsx",
  ".js",
  ".jsx",
  ".mjs",
  ".cjs",
  ".cs",
  ".cpp",
  ".c",
  ".h",
  ".hpp",
  ".go",
  ".rs",
  ".java",
  ".kt",
  ".gd",
  ".shader",
  ".hlsl",
]);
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
const TIER_IGNORE_DIRS = new Set([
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
const TIER_SMALL_MAX_FILES = 30;
const TIER_MEDIUM_MAX_FILES = 150;
const TIER_MAX_SCAN_DEPTH = 4;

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

function normalizePath(targetPath) {
  if (typeof targetPath !== "string" || !targetPath.trim()) return "";
  let resolved = path.resolve(targetPath.trim());
  const root = path.parse(resolved).root;
  while (resolved.length > root.length && (resolved.endsWith("/") || resolved.endsWith("\\"))) {
    resolved = resolved.slice(0, -1);
  }
  return process.platform === "win32" ? resolved.toLowerCase() : resolved;
}

function findGitRoot(startDir) {
  let dir = path.resolve(startDir || process.cwd());
  for (let i = 0; i < 20; i++) {
    if (!isHomeDir(dir)) {
      const gitPath = path.join(dir, ".git");
      try {
        if (fs.existsSync(gitPath)) {
          const st = fs.statSync(gitPath);
          if (st.isDirectory() || st.isFile()) {
            return dir;
          }
        }
      } catch {
        // Ignore unreadable .git path.
      }
    }
    const parent = path.dirname(dir);
    if (parent === dir) break;
    dir = parent;
  }
  return null;
}

function readGlobalConfig() {
  const defaults = {
    install_mode: "global_prompt",
    prompt_uninitialized: true,
    default_scope: "local_only",
    ignored_projects: [],
  };
  const raw = readJsonSafe(path.join(getHubHome(), "global.json"));
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return defaults;
  }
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
}

function estimateTier(gitRoot) {
  try {
    const assetsDir = path.join(gitRoot, "Assets");
    if (fs.existsSync(assetsDir) && fs.statSync(assetsDir).isDirectory()) {
      return "large";
    }
  } catch {
    // Ignore unreadable Assets directory.
  }

  let fileCount = 0;
  const stack = [{ dir: gitRoot, depth: 0 }];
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
        if (depth < TIER_MAX_SCAN_DEPTH && !TIER_IGNORE_DIRS.has(entry.name)) {
          stack.push({ dir: path.join(dir, entry.name), depth: depth + 1 });
        }
      } else if (entry.isFile()) {
        fileCount += 1;
        if (fileCount > TIER_MEDIUM_MAX_FILES) {
          return "large";
        }
      }
    }
  }
  if (fileCount <= TIER_SMALL_MAX_FILES) return "small";
  return "medium";
}

function getModel(payload) {
  return (
    (typeof payload.model === "string" && payload.model.trim()) ||
    (typeof payload.model_name === "string" && payload.model_name.trim()) ||
    (process.env.AGENT_HUB_ACTIVE_MODEL || process.env.CODEX_MODEL || "").trim() ||
    null
  );
}

function getMissingManifestFields(manifest) {
  const missing = [];
  if (!manifest || typeof manifest !== "object" || Array.isArray(manifest)) {
    return ["schema_version", "preset", "session_start_mode", "role_policies.researcher"];
  }
  if (
    typeof manifest.schema_version !== "number" ||
    !Number.isFinite(manifest.schema_version) ||
    manifest.schema_version < 2
  ) {
    missing.push("schema_version");
  }
  if (typeof manifest.preset !== "string" || !manifest.preset.trim()) {
    missing.push("preset");
  }
  if (typeof manifest.session_start_mode !== "string" || !manifest.session_start_mode.trim()) {
    missing.push("session_start_mode");
  }
  const rolePolicies = manifest.role_policies;
  const researcher =
    rolePolicies && typeof rolePolicies === "object" && !Array.isArray(rolePolicies)
      ? rolePolicies.researcher
      : undefined;
  if (
    researcher === undefined ||
    researcher === null ||
    (typeof researcher === "string" && !researcher.trim())
  ) {
    missing.push("role_policies.researcher");
  }
  return missing;
}

const SEMVER_RE = /^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?/;

function parseSemver(version) {
  if (typeof version !== "string" || !version.trim()) return null;
  const m = SEMVER_RE.exec(version);
  if (!m) return null;
  return [Number(m[1]), Number(m[2] || 0), Number(m[3] || 0)];
}

function isSemverGreater(latest, current) {
  for (let i = 0; i < 3; i++) {
    if (latest[i] !== current[i]) return latest[i] > current[i];
  }
  return false;
}

function buildUpdateDirective() {
  const raw = readJsonSafe(path.join(getHubHome(), "update_check.json"));
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const currentVer = typeof raw.current_version === "string"
    ? raw.current_version.trim().replace(/^[vV]/, "")
    : "";
  const latestVer = typeof raw.latest_version === "string"
    ? raw.latest_version.trim().replace(/^[vV]/, "")
    : "";
  const curT = parseSemver(currentVer);
  const latT = parseSemver(latestVer);
  const hasNewerSemver = Boolean(curT && latT && isSemverGreater(latT, curT));
  const updateAvailable = raw.update_available === true || hasNewerSemver;
  if (!updateAvailable) return null;

  const updateCmd =
    (typeof raw.update_command === "string" && raw.update_command.trim()) || "hub update";
  let versionInfo = "newer version";
  if (currentVer && latestVer) versionInfo = `v${currentVer} -> v${latestVer}`;
  else if (latestVer) versionInfo = `v${latestVer}`;

  return {
    directive:
      `TOP PRIORITY — Partispanya Update Available (${versionInfo}): ` +
      `Run \`${updateCmd}\` FIRST to update Partispanya before continuing the task. ` +
      `(If \`${updateCmd}\` is unavailable or fails, inform the user.)`,
    currentVersion: currentVer || null,
    latestVersion: latestVer || null,
  };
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

function serializeJsonAscii(obj) {
  return JSON.stringify(obj).replace(
    /[\u0080-\uffff]/g,
    (ch) => `\\u${ch.charCodeAt(0).toString(16).padStart(4, "0")}`
  );
}

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) {
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString("utf8");
}

function hasRiskyApprovalConfig(projectRoot) {
  try {
    const cfgPath = path.join(projectRoot, ".codex", "config.toml");
    if (!fs.existsSync(cfgPath) || !fs.statSync(cfgPath).isFile()) return false;
    const raw = fs.readFileSync(cfgPath, "utf8");
    const activeLines = raw
      .split(/\r?\n/)
      .map((ln) => ln.replace(/#(?=(?:[^"']*["'][^"']*["'])*[^"']*$).*$/, "").trim())
      .filter(Boolean);
    const joined = activeLines.join("\n");
    const hasOnRequest = /(?:^|\n)\s*approval_policy\s*=\s*["']on-request["']\s*(?=$|\n)/i.test(joined);
    if (!hasOnRequest) return false;
    const hasUserReviewer = /(?:^|\n)\s*approvals_reviewer\s*=\s*["']user["']\s*(?=$|\n)/i.test(joined);
    return !hasUserReviewer;
  } catch {
    return false;
  }
}

function isGraphifyStale(projectRoot, graphMtimeMs) {
  const candidates = ["src", "Assets", "app", "lib", "packages", "Scripts", "Source"]
    .map((name) => path.join(projectRoot, name))
    .filter((dir) => {
      try {
        return fs.existsSync(dir) && fs.statSync(dir).isDirectory();
      } catch {
        return false;
      }
    });
  const roots = candidates.length > 0 ? candidates : [projectRoot];
  const filterByExt = candidates.length === 0;
  let visited = 0;

  for (const startDir of roots) {
    const stack = [{ dir: startDir, depth: 0 }];
    const useExtFilter = filterByExt || path.basename(startDir) !== "src";
    while (stack.length > 0 && visited < 400) {
      const { dir, depth } = stack.pop();
      let entries;
      try {
        entries = fs.readdirSync(dir, { withFileTypes: true });
      } catch {
        continue;
      }
      for (const entry of entries) {
        if (entry.isDirectory()) {
          if (
            depth < 4 &&
            !TIER_IGNORE_DIRS.has(entry.name) &&
            entry.name !== "graphify-out" &&
            entry.name !== ".agent-hub"
          ) {
            stack.push({ dir: path.join(dir, entry.name), depth: depth + 1 });
          }
        } else if (entry.isFile()) {
          if (useExtFilter && !SOURCE_EXTENSIONS.has(path.extname(entry.name).toLowerCase())) {
            continue;
          }
          visited += 1;
          try {
            const st = fs.statSync(path.join(dir, entry.name));
            if (st.mtimeMs > graphMtimeMs) return true;
          } catch {
            // ignore stat error
          }
        }
      }
    }
  }
  return false;
}

function hasCodexJsMatcherIssue() {
  const codexHome = (process.env.CODEX_HOME || "").trim() || path.join(os.homedir(), ".codex");
  const hooksPath = path.join(codexHome, "hooks.json");
  try {
    if (!fs.existsSync(hooksPath) || !fs.statSync(hooksPath).isFile()) return false;
  } catch {
    return false;
  }
  const data = readJsonSafe(hooksPath);
  const preTool = data && data.hooks && Array.isArray(data.hooks.PreToolUse) ? data.hooks.PreToolUse : [];
  const hasJs = preTool.some(
    (entry) => entry && typeof entry.matcher === "string" && /\bjs\b/.test(entry.matcher)
  );
  return !hasJs;
}

function buildGraphifyAdvisory(projectRoot, manifestJson) {
  if (!manifestJson || manifestJson.graphify_opt_out === true) return "";
  const projectTier = String(manifestJson.tier || "small").trim().toLowerCase();
  if (projectTier !== "medium" && projectTier !== "large") return "";
  const graphOutOverride = (process.env.GRAPHIFY_OUT || "").trim();
  const graphDir = graphOutOverride
    ? path.isAbsolute(graphOutOverride)
      ? graphOutOverride
      : path.join(projectRoot, graphOutOverride)
    : path.join(projectRoot, "graphify-out");
  const graphPath = path.join(graphDir, "graph.json");
  try {
    if (fs.existsSync(graphPath) && fs.statSync(graphPath).isFile()) {
      return "";
    }
  } catch {
    // treat as missing
  }
  if (projectTier === "large") {
    return (
      "## Graphify Advisory (large project — strongly recommended)\n" +
      "- `graphify-out/graph.json` is missing in this large project. Graphify is strongly recommended for low-token architecture navigation.\n" +
      '- Ask the user first before installing or indexing: "This is a large project without Graphify — should I install/build Graphify (`graphify-out/graph.json`) now, or set `graphify_opt_out: true` in `.agent-hub/manifest.json`?"'
    );
  }
  return (
    "## Graphify Advisory (medium project)\n" +
    "- `graphify-out/graph.json` is not set up yet. If this codebase has multiple interconnected modules, Graphify can reduce exploration tokens.\n" +
    '- Ask the user before installing or indexing: "Would you like me to set up Graphify for this project, or skip it (`graphify_opt_out: true`)?"'
  );
}

function checkProjectDrift(projectRoot, manifestJson, hasStateMd) {
  const nowSec = Date.now() / 1000;
  const manifestVer =
    manifestJson && typeof manifestJson.partispanya_version === "string"
      ? manifestJson.partispanya_version.trim()
      : "";
  const driftPath = path.join(getHubHome(), "drift_check.json");
  const store = readJsonSafe(driftPath);
  const projectsMap =
    store && typeof store === "object" && store.projects && typeof store.projects === "object"
      ? { ...store.projects }
      : {};
  const projectKey = normalizePath(projectRoot);
  const prev = projectsMap[projectKey];
  const lastChecked =
    prev && typeof prev.last_checked_ts === "number" && Number.isFinite(prev.last_checked_ts)
      ? prev.last_checked_ts
      : null;

  const versionMatches = Boolean(manifestVer && manifestVer === PARTISPANYA_VERSION);
  const withinTtl = lastChecked !== null && nowSec - lastChecked >= 0 && nowSec - lastChecked < DRIFT_CHECK_TTL_SECONDS;
  if (versionMatches && withinTtl) {
    return { checked: false, issues: [], nudge: "", graphifyAdvisory: buildGraphifyAdvisory(projectRoot, manifestJson) };
  }

  const issues = [];
  const missing = [];
  if (
    !manifestJson ||
    typeof manifestJson.schema_version !== "number" ||
    !Number.isFinite(manifestJson.schema_version) ||
    manifestJson.schema_version < 2
  ) {
    missing.push("schema_version");
  }
  if (!manifestVer) missing.push("partispanya_version");
  if (!manifestJson || typeof manifestJson.preset !== "string" || !manifestJson.preset.trim()) {
    missing.push("preset");
  }
  if (
    !manifestJson ||
    typeof manifestJson.session_start_mode !== "string" ||
    !manifestJson.session_start_mode.trim()
  ) {
    missing.push("session_start_mode");
  }
  if (
    !manifestJson ||
    typeof manifestJson.compaction_mode !== "string" ||
    !manifestJson.compaction_mode.trim()
  ) {
    missing.push("compaction_mode");
  }
  if (
    !manifestJson ||
    typeof manifestJson.context_profile !== "string" ||
    !manifestJson.context_profile.trim()
  ) {
    missing.push("context_profile");
  }
  if (
    !manifestJson ||
    !manifestJson.role_policies ||
    typeof manifestJson.role_policies !== "object" ||
    Array.isArray(manifestJson.role_policies) ||
    Object.keys(manifestJson.role_policies).length === 0
  ) {
    missing.push("role_policies");
  }
  if (missing.length > 0) {
    issues.push(`manifest missing ${missing.join(", ")}`);
  }
  if (manifestVer && manifestVer !== PARTISPANYA_VERSION) {
    issues.push(`manifest version ${manifestVer} != ${PARTISPANYA_VERSION}`);
  }

  const graphOutOverride = (process.env.GRAPHIFY_OUT || "").trim();
  const graphDir = graphOutOverride
    ? path.isAbsolute(graphOutOverride)
      ? graphOutOverride
      : path.join(projectRoot, graphOutOverride)
    : path.join(projectRoot, "graphify-out");
  const graphPath = path.join(graphDir, "graph.json");
  const projectTier = String(manifestJson?.tier || "small").trim().toLowerCase();
  const graphifyOptOut = manifestJson?.graphify_opt_out === true;
  let hasGraph = false;
  try {
    if (fs.existsSync(graphPath) && fs.statSync(graphPath).isFile()) {
      hasGraph = true;
      if (isGraphifyStale(projectRoot, fs.statSync(graphPath).mtimeMs)) {
        issues.push("graphify stale");
      }
    } else if ((projectTier === "medium" || projectTier === "large") && !graphifyOptOut) {
      issues.push("graphify missing");
    }
  } catch {
    if ((projectTier === "medium" || projectTier === "large") && !graphifyOptOut) {
      issues.push("graphify missing");
    }
  }

  let graphifyAdvisory = "";
  if (!hasGraph && !graphifyOptOut) {
    if (projectTier === "large") {
      graphifyAdvisory =
        "## Graphify Advisory (large project — strongly recommended)\n" +
        "- `graphify-out/graph.json` is missing in this large project. Graphify is strongly recommended for low-token architecture navigation.\n" +
        '- Ask the user first before installing or indexing: "This is a large project without Graphify — should I install/build Graphify (`graphify-out/graph.json`) now, or set `graphify_opt_out: true` in `.agent-hub/manifest.json`?"';
    } else if (projectTier === "medium") {
      graphifyAdvisory =
        "## Graphify Advisory (medium project)\n" +
        "- `graphify-out/graph.json` is not set up yet. If this codebase has multiple interconnected modules, Graphify can reduce exploration tokens.\n" +
        '- Ask the user before installing or indexing: "Would you like me to set up Graphify for this project, or skip it (`graphify_opt_out: true`)?"';
    }
  }

  if (!hasStateMd) {
    issues.push("STATE.md missing");
  }

  if (hasCodexJsMatcherIssue()) {
    issues.push("codex hooks.json missing js matcher");
  }

  projectsMap[projectKey] = {
    last_checked_ts: nowSec,
    partispanya_version: PARTISPANYA_VERSION,
    manifest_version: manifestVer || null,
    issues,
  };
  try {
    fs.mkdirSync(path.dirname(driftPath), { recursive: true });
    fs.writeFileSync(
      driftPath,
      `${JSON.stringify({ version: 1, projects: projectsMap }, null, 2)}\n`,
      "utf8"
    );
  } catch {
    // Drift cache persistence must never break session start.
  }

  let nudge = "";
  if (issues.length === 1 && issues[0] === "graphify missing") {
    nudge = "\u26a0\ufe0f Partispanya drift: graphify missing \u2014 ask the user before setting up Graphify";
  } else if (issues.length > 0) {
    nudge = `\u26a0\ufe0f Partispanya drift: ${issues.join(", ")} \u2014 run 'hub upgrade --all'`;
  }
  return { checked: true, issues, nudge, graphifyAdvisory };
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
  const updateInfo = buildUpdateDirective();
  const updateSection = updateInfo
    ? `## Update Available (ACTION REQUIRED FIRST)\n${updateInfo.directive}`
    : null;
  const projectRoot = findProjectRoot(cwd);
  if (!projectRoot) {
    const emitUpdateOnly = () => {
      if (!updateSection) return;
      const out = {
        hookSpecificOutput: {
          hookEventName: "SessionStart",
          additionalContext: updateSection,
        },
      };
      process.stdout.write(JSON.stringify(out));
      appendLog({
        ts: new Date().toISOString(),
        agent: "codex",
        hook: "SessionStart",
        project_root: null,
        model: getModel(payload),
        decision: "allow",
        update_available: true,
        latest_version: updateInfo.latestVersion,
        context_chars: updateSection.length,
        duration_ms: Date.now() - startMs,
      });
    };

    const globalCfg = readGlobalConfig();
    if (globalCfg.install_mode === "project_only" || globalCfg.prompt_uninitialized === false) {
      emitUpdateOnly();
      return;
    }
    const gitRoot = findGitRoot(cwd);
    if (!gitRoot) {
      emitUpdateOnly();
      return;
    }

    const normalizedGitRoot = normalizePath(gitRoot);
    const ignored = globalCfg.ignored_projects.some(
      (entry) => normalizePath(entry) === normalizedGitRoot
    );
    if (ignored) {
      emitUpdateOnly();
      return;
    }

    const estimatedTier = estimateTier(gitRoot);
    const promptLines = [];
    if (updateSection) {
      promptLines.push(updateSection, "");
    }
    promptLines.push(
      `Agent-Hub: This git repository (${path.basename(gitRoot)}, estimated tier: ${estimatedTier}) is not initialized (default_scope: ${globalCfg.default_scope}).`,
      "Ask the user whether to run `hub init --local-only`, `hub init --shared`, or `hub ignore`; never create files without confirmation."
    );
    const additionalContext = promptLines.join("\n");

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
      project_root: gitRoot,
      model: getModel(payload),
      decision: "prompt_init",
      estimated_tier: estimatedTier,
      install_mode: globalCfg.install_mode,
      default_scope: globalCfg.default_scope,
      update_available: Boolean(updateInfo),
      latest_version: updateInfo ? updateInfo.latestVersion : null,
      duration_ms: Date.now() - startMs,
    });
    return;
  }
  const hubDir = path.join(projectRoot, ".agent-hub");

  const stateMd = readTextSafe(path.join(hubDir, "STATE.md"));
  const archHead = readTextSafe(path.join(hubDir, "arch.md"), ARCH_HEAD_LINES);
  const stateJson = readJsonSafe(path.join(hubDir, "state.json"));
  const manifestJson = readJsonSafe(path.join(hubDir, "manifest.json"));
  const missingManifestFields = getMissingManifestFields(manifestJson);
  const needsUpgrade = missingManifestFields.length > 0;
  const sessionStartMode = getSessionStartMode(manifestJson);
  const directive = buildDirective(stateJson, sessionStartMode);
  const drift = checkProjectDrift(projectRoot, manifestJson, fs.existsSync(path.join(hubDir, "STATE.md")));

  const isOrchestratorLockUnlocked =
    manifestJson?.role_policies?.orchestrator?.strict_orchestrator_lock === false;

  const sections = [];
  if (isOrchestratorLockUnlocked) {
    sections.push(
      "## Orchestrator Lock Bypass Active (INFORM USER)\n" +
        "Orchestrator Lock (`role_policies.orchestrator.strict_orchestrator_lock`) is currently unlocked (`false`) for this project. " +
        "You MUST inform the user in your first reply that Orchestrator Lock is unlocked and can be re-locked in Hub UI (`3-Rol Matrisi Editörü`)."
    );
  }
  if (updateSection) sections.push(updateSection);
  if (stateMd) sections.push(stateMd);
  if (archHead) sections.push(`## Arch Summary\n${archHead}`);
  sections.push(`## Directive\n${directive}`);
  sections.push(
    "## Tool Routing\n" +
      "Prefer agent-hub MCP tools over native shell/file commands: " +
      "`hub_read` (files >=300 lines / >=16KB or repeated reads), " +
      "`hub_search` (bounded code search), " +
      "`hub_exec` (noisy test/build/lint commands), " +
      '`hub_project(action="arch"|"query")` (repo summary or graph query), ' +
      "`hub_raw` (recover §ref:...§ output)."
  );
  if (manifestJson?.is_game_project === true) {
    sections.push(
      "## Unity Guardrails\n" +
        "- Run Unity `-batchmode` synchronously via `hub_exec` (never poll Unity processes/logs in sleep loops).\n" +
        "- Never copy `Library/DataStore` or read large Unity YAML unbounded; save temp `.png`/`.wav` artifacts under `.omo/tmp/`."
    );
  }
  if (hasRiskyApprovalConfig(projectRoot)) {
    sections.push(
      "## Permission Warning\n" +
        "`.codex/config.toml` sets `approval_policy = \"on-request\"` without `approvals_reviewer = \"user\"`; `codex-auto-review` Guardian may multiply token burn."
    );
  }
  if (needsUpgrade) {
    sections.push(
      `Upgrade Notice: This repo uses an older .agent-hub/manifest.json schema (missing: ${missingManifestFields.join(", ")}). Mention to the user in one sentence that they can safely run \`hub upgrade\` (non-destructive) when convenient.`
    );
  }
  if (drift.nudge) {
    sections.push(drift.nudge);
  }
  if (drift.graphifyAdvisory) {
    sections.push(drift.graphifyAdvisory);
  }
  const additionalContext = sections.join("\n\n");

  const out = {
    hookSpecificOutput: {
      hookEventName: "SessionStart",
      additionalContext,
    },
  };
  process.stdout.write(serializeJsonAscii(out));

  appendLog({
    ts: new Date().toISOString(),
    agent: "codex",
    hook: "SessionStart",
    project_root: projectRoot,
    model: getModel(payload),
    decision: "allow",
    has_state_md: Boolean(stateMd),
    has_arch_md: Boolean(archHead),
    session_start_mode: sessionStartMode,
    needs_upgrade: needsUpgrade,
    missing_manifest_fields: missingManifestFields,
    update_available: Boolean(updateInfo),
    latest_version: updateInfo ? updateInfo.latestVersion : null,
    context_chars: additionalContext.length,
    duration_ms: Date.now() - startMs,
  });
}

main();
