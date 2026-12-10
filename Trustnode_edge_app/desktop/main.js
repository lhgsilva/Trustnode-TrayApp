const electron = require("electron");
const { app, BrowserWindow, Menu, Tray, nativeImage, dialog, ipcMain } = electron;
const { spawn, execFileSync } = require("child_process");
const path = require("path");
const fs = require("fs");
const http = require("http");
const net = require("net");
const os = require("os");
const { URL } = require("url");
const workspaceDetector = require("./workspace_detector");

// Set by detectAndChooseWorkspace() before backend spawn. Read by
// resolveBackendDataDir() (legacy auto-detect kept as fallback). Forces
// the backend to a known, user-chosen location.
let chosenWorkspaceDataDir = "";

// Phase 3d (operator 2026-06-18): initialize Sentry as early as possible
// so any uncaught error in main.js boot is captured. Opt-in via the
// TRUSTNODE_SENTRY_DSN env var (set by the installer or systemd unit
// on customer machines, NOT bundled in the EXE). Free tier suffices.
try {
  const dsn = String(process.env.TRUSTNODE_SENTRY_DSN || "").trim();
  if (dsn) {
    const Sentry = require("@sentry/electron/main");
    Sentry.init({
      dsn,
      release: process.env.TRUSTNODE_RELEASE_TAG || "edge-dev",
      environment: process.env.TRUSTNODE_SENTRY_ENV || "production",
      tracesSampleRate: 0.0,
      sendDefaultPii: false,
      // Only ship errors and fatals — preserve the 5K/month budget.
      beforeSend(event) {
        const lvl = String(event.level || "error").toLowerCase();
        if (lvl === "error" || lvl === "fatal") return event;
        return null;
      },
    });
  }
} catch (_) { /* never block boot on telemetry */ }

// ── Early boot-error logger (operator 2026-06-15: "the exe never
// even shows the splash on the other PC"). Anything that throws
// before the splash window opens lands in
// %LOCALAPPDATA%\TrustNode\boot-error.log so we have something to
// inspect on customer machines where the EXE silently exits.
const BOOT_LOG_DIR = (() => {
  try {
    const base = process.env.LOCALAPPDATA || os.homedir();
    const dir = path.join(base, "TrustNode");
    fs.mkdirSync(dir, { recursive: true });
    return dir;
  } catch (_) { return os.tmpdir(); }
})();
const BOOT_LOG_PATH = path.join(BOOT_LOG_DIR, "boot-error.log");
function bootLog(line) {
  try {
    fs.appendFileSync(BOOT_LOG_PATH, `[${new Date().toISOString()}] ${line}\n`);
  } catch (_) { /* writing the log must never crash boot */ }
}
process.on("uncaughtException", (err) => {
  bootLog(`uncaughtException: ${err && err.stack || err}`);
  // Operator 2026-08-21 (NO-ORPHANS): an exception before the main window
  // exists must not leave an invisible Electron + backend behind.
  try { if (typeof bootPhase !== "undefined" && bootPhase !== "ready") abortBoot(`uncaughtException during boot: ${err && err.message || err}`, 1); } catch (_) {}
});
process.on("unhandledRejection", (reason) => {
  bootLog(`unhandledRejection: ${reason && reason.stack || reason}`);
  try { if (typeof bootPhase !== "undefined" && bootPhase !== "ready") abortBoot(`unhandledRejection during boot: ${reason && reason.message || reason}`, 1); } catch (_) {}
});
bootLog(`boot start v${(() => { try { return app.getVersion(); } catch { return "?"; } })()} pid=${process.pid}`);

// ── First-window safety (operator 2026-10-22) ─────────────────────────────
// A machine whose graphics stack cannot create the FIRST BrowserWindow takes
// the process down natively. There is no JS exception, so the handlers above
// never fire and nothing is written. It then looks like "the backend never
// started", because the backend is spawned AFTER the splash.
//
// A breadcrumb is written immediately before the first window is created and
// removed once one exists. Finding it at startup therefore means the PREVIOUS
// launch died in exactly that window, so this launch falls back to software
// rendering and says so. The fallback is sticky: a machine known to fail this
// way stays on software rendering instead of failing every other launch.
//
// It lives in BOOT_LOG_DIR because that path is computed WITHOUT Electron -
// app.getPath() is not usable this early, and on a machine that has never run
// the app it is the only location known to be writable.
const FIRST_WINDOW_PENDING = path.join(BOOT_LOG_DIR, "first-window-pending");
const GPU_UNSAFE_MARKER = path.join(BOOT_LOG_DIR, "gpu-unsafe");

function markFirstWindowPending() {
  try { fs.writeFileSync(FIRST_WINDOW_PENDING, new Date().toISOString()); } catch (_) {}
}
function clearFirstWindowPending() {
  try { if (fs.existsSync(FIRST_WINDOW_PENDING)) fs.unlinkSync(FIRST_WINDOW_PENDING); } catch (_) {}
}

(() => {
  let reason = "";
  try {
    const argv = process.argv.slice(1).map((a) => String(a).toLowerCase());
    const envAsked = ["1", "true", "yes", "on"].includes(
      String(process.env.TRUSTNODE_DISABLE_GPU || "").trim().toLowerCase(),
    );
    if (argv.includes("--disable-gpu") || argv.includes("--safe-mode") || envAsked) {
      reason = "asked for explicitly (--disable-gpu / --safe-mode / TRUSTNODE_DISABLE_GPU)";
    } else if (fs.existsSync(GPU_UNSAFE_MARKER)) {
      reason = "this machine has failed to create a window with GPU rendering before";
    } else if (fs.existsSync(FIRST_WINDOW_PENDING)) {
      reason = "the previous launch died while creating its first window";
      try { fs.writeFileSync(GPU_UNSAFE_MARKER, new Date().toISOString()); } catch (_) {}
    }
  } catch (err) {
    // Never let the safety check itself stop the app starting.
    try { bootLog(`first-window safety check failed (ignored): ${err && err.message || err}`); } catch (_) {}
  }
  if (reason) {
    try {
      app.disableHardwareAcceleration();
      bootLog(`GPU rendering DISABLED for this launch: ${reason}`);
    } catch (err) {
      bootLog(`could not disable GPU rendering: ${err && err.message || err}`);
    }
  }
})();

let mainWindow = null;
let splashWindow = null;
let tray = null;
// Operator 2026-08-21 (NO-ORPHANS FIX): boot state machine. Rule: while the
// app is booting there must ALWAYS be something visible (splash, then main
// window). If the splash is closed, boot throws, or nothing is visible for
// 15 s, the whole process tree is torn down — Electron, renderer/GPU children,
// backend (taskkill /T), tray — so an aborted start never leaves invisible
// processes the user has to hunt in Task Manager.
let bootPhase = "booting";        // booting | ready | aborted
let mainWindowShown = false;
let splashClosingByApp = false;
let headlessWatchdogTimer = null;
let headlessSinceMs = 0;

function abortBoot(reason, code = 1) {
  if (bootPhase === "aborted") return;
  bootPhase = "aborted";
  bootLog(`BOOT ABORTED: ${reason} (exit ${code})`);
  try { logBackend(`BOOT ABORTED: ${reason} (exit ${code}) — tearing down every process`); } catch (_) {}
  try { quitting = true; } catch (_) {}
  app.isQuiting = true;
  try { if (headlessWatchdogTimer) { clearInterval(headlessWatchdogTimer); headlessWatchdogTimer = null; } } catch (_) {}
  try { stopBackendSupervisor(); } catch (_) {}
  try { stopBackend(); } catch (_) {}
  try { killBackendImageNamesWindows(); } catch (_) {}
  try { if (tray) { tray.destroy(); tray = null; } } catch (_) {}
  try {
    for (const w of BrowserWindow.getAllWindows()) {
      try { w.destroy(); } catch (_) {}
    }
  } catch (_) {}
  try { app.exit(code); } catch (_) {}
  setTimeout(() => { try { process.exit(code); } catch (_) {} }, 2000);
}

function anyWindowVisible() {
  try {
    return BrowserWindow.getAllWindows().some((w) => {
      try { return !w.isDestroyed() && (w.isVisible() || w.isMinimized()); } catch (_) { return false; }
    });
  } catch (_) {
    return false;
  }
}

// Headless watchdog: armed once the splash exists. Fires when nothing has
// been visible for 15 s during boot, or when the main window has not
// appeared 90 s after we asked for it.
function startHeadlessWatchdog() {
  if (headlessWatchdogTimer) return;
  const readyAskedAt = { t: 0 };
  headlessWatchdogTimer = setInterval(() => {
    if (bootPhase === "aborted") return;
    if (mainWindowShown) {
      clearInterval(headlessWatchdogTimer);
      headlessWatchdogTimer = null;
      return;
    }
    const now = Date.now();
    if (bootPhase === "ready") {
      if (!readyAskedAt.t) readyAskedAt.t = now;
      if (now - readyAskedAt.t > 90000 && !anyWindowVisible()) {
        abortBoot("main window never appeared within 90 s of boot completing", 1);
      }
      return;
    }
    if (anyWindowVisible()) {
      headlessSinceMs = 0;
      return;
    }
    if (!headlessSinceMs) headlessSinceMs = now;
    if (now - headlessSinceMs >= 15000) {
      abortBoot("no window visible for 15 s during boot (splash closed or failed)", 0);
    }
  }, 3000);
}
let backendProc = null;
let backendExited = false;
let backendExitCode = null;
const backendLogs = [];
let ownsBackendProcess = false;
// Operator 2026-08-21 (BOOT-HEALTH FIX): when we spawned the backend, so the
// splash wait can log spawn->first-200 timings the release gate asserts on.
let backendSpawnAtMs = 0;
let backendMonitorTimer = null;
// 2026-12-06, customer edge: ONE backend start at a time. startBackend() clears
// nothing itself, but between "old one stopped" and "new one spawned" it spends
// seconds probing ports 8000-8009 - and in that gap the 10 s supervisor saw no
// backend and started a second one. The in-flight promise makes every caller
// share the start that is already running.
let backendStartPromise = null;
// Children we stopped on purpose. Their exit is not a crash and must not
// trigger the crash-respawn path (which would start yet another backend).
const deliberatelyStoppedProcs = new WeakSet();
// Last "[trustnode][boot] state: ..." line the backend printed, so the splash
// can say WHAT it is doing instead of only how long it has taken.
let backendBootState = "";
const APP_DISPLAY_NAME = "TrustNode";
const APP_WINDOW_TITLE = "TrustNode";
const BACKEND_EXE_NAME = "trustnode-service.exe";
const LEGACY_USER_DATA_DIR = "trustnode-edge-desktop";
const PREVIOUS_USER_DATA_DIRS = ["trustnode-desktop"];

// Override the app name BEFORE the single-instance request so any Windows
// shell prompts (jump list, "More info" prompts, OS dialogs) show TrustNode
// instead of the default "Electron". Setting it on the app instance alone
// is not enough — process.title also drives the right-click context menu
// label on Windows for the running process.
try { app.setName(APP_DISPLAY_NAME); } catch (_) {}
try { if (process && process.title) process.title = APP_DISPLAY_NAME; } catch (_) {}
if (process.platform === "win32") {
  try { app.setAppUserModelId("com.trustnode.edge"); } catch (_) {}
}

// Sweep stale backend processes left over from a previous version's
// crash / unclean exit. Operator 2026-06-15: upgrading on top of an
// existing install left a zombie trustnode-service.exe holding the
// file lock, so the installer couldn't overwrite it and the new
// Electron shell couldn't bind to its port. Kill silently — if the
// process truly belongs to a running instance, the singleton lock
// below will pick that up. ONLY runs on Windows.
// Probe whether <port> is currently bound on 127.0.0.1. We use this
// after a kill sweep to make sure Windows fully released the socket
// before we spawn the new backend (Windows TIME_WAIT can keep the
// port "in use" for a few hundred ms after the owner exits).
function isPortBoundSync(port, host = "127.0.0.1", timeoutMs = 250) {
  return new Promise((resolve) => {
    const sk = new net.Socket();
    let done = false;
    const finish = (bound) => { if (done) return; done = true; try { sk.destroy(); } catch (_) {} resolve(bound); };
    sk.setTimeout(timeoutMs);
    sk.once("connect", () => finish(true));
    sk.once("timeout", () => finish(false));
    sk.once("error", () => finish(false));
    try { sk.connect(port, host); } catch (_) { finish(false); }
  });
}

// Find PIDs listening on <port> via netstat. Returns an array of
// numeric PIDs (deduped). Used to take down a zombie that taskkill
// /IM missed because the exe was renamed or running under a wrapper.
function findPidsListeningOnPort(port) {
  if (process.platform !== "win32") return [];
  try {
    const out = execFileSync("netstat.exe", ["-ano", "-p", "TCP"], {
      encoding: "utf8",
      timeout: 3000,
    });
    const pids = new Set();
    const portTok = `:${port}`;
    for (const line of out.split(/\r?\n/)) {
      if (!line.includes("LISTENING")) continue;
      if (!line.includes(portTok)) continue;
      const parts = line.trim().split(/\s+/);
      const pid = parseInt(parts[parts.length - 1], 10);
      if (Number.isFinite(pid) && pid > 0) pids.add(pid);
    }
    return Array.from(pids);
  } catch (_) { return []; }
}

function killPidsHard(pids) {
  if (process.platform !== "win32" || !pids.length) return;
  for (const pid of pids) {
    try {
      execFileSync("taskkill.exe", ["/F", "/T", "/PID", String(pid)], {
        stdio: ["ignore", "ignore", "ignore"],
        timeout: 3000,
      });
    } catch (_) {}
  }
}

function sweepStaleBackend() {
  if (process.platform !== "win32") return;
  // Operator 2026-06-18: kill ALL legacy backend image names. Older
  // builds shipped as "backend.exe"; the current name is
  // "trustnode-service.exe". A machine upgraded from <0.0.9 may have a
  // zombie of the old name still holding port 8000 and (worse) a write
  // lock on the legacy app_store SQLite — which would otherwise make the
  // freshly-spawned new backend hang on its first DB write.
  const legacyImageNames = [BACKEND_EXE_NAME, "backend.exe", "trustnode-edge.exe"];
  for (const imageName of legacyImageNames) {
    try {
      execFileSync("taskkill.exe", ["/F", "/T", "/IM", imageName], {
        stdio: ["ignore", "ignore", "ignore"],
        timeout: 4000,
      });
      bootLog(`stale backend swept: ${imageName}`);
    } catch (err) {
      // 128 = no such process: the happy path. Anything else (access denied
      // for a service started as administrator) used to vanish here.
      const status = err && err.status;
      if (status !== 128) bootLog(`stale backend sweep for ${imageName} failed (taskkill status ${status ?? "?"})`);
    }
  }
}
const gotSingleInstanceLock = app.requestSingleInstanceLock();
bootLog(`singleton lock acquired=${gotSingleInstanceLock}`);
// Operator 2026-08-21 (NO-ORPHANS): the stale-backend sweep used to run BEFORE
// this lock check, so a SECOND launch (user double-clicks again because nothing
// is visible) killed the FIRST instance's live backend and then quit — leaving
// the first instance headless with a respawning supervisor (08-18 log storm).
// Only the lock holder may sweep.
if (gotSingleInstanceLock) {
  try { sweepStaleBackend(); } catch (err) { bootLog(`sweep failed: ${err && err.message || err}`); }
}

if (!gotSingleInstanceLock) {
  try {
    dialog.showMessageBoxSync({
      type: "warning",
      title: "Trustnode Already Running",
      message: "Trustnode is already running (possibly minimized to tray).",
      detail:
        "Close the existing Trustnode instance from the tray or use the restart script to relaunch cleanly.",
      buttons: ["OK"],
      noLink: true,
    });
  } catch (_) {}
  app.quit();
  try {
    process.exit(0);
  } catch (_) {}
}

function dirHasFiles(dirPath) {
  try {
    return fs.existsSync(dirPath) && fs.statSync(dirPath).isDirectory() && fs.readdirSync(dirPath).length > 0;
  } catch (_) {
    return false;
  }
}

function copyDirRecursive(srcDir, destDir) {
  if (!fs.existsSync(srcDir)) return;
  fs.mkdirSync(destDir, { recursive: true });
  for (const entry of fs.readdirSync(srcDir, { withFileTypes: true })) {
    const srcPath = path.join(srcDir, entry.name);
    const destPath = path.join(destDir, entry.name);
    if (entry.isDirectory()) {
      copyDirRecursive(srcPath, destPath);
    } else if (entry.isFile()) {
      if (!fs.existsSync(destPath)) {
        fs.copyFileSync(srcPath, destPath);
      }
    }
  }
}

// Keep one stable profile path across renamed builds so gateways/devices/db configs are preserved.
try {
  const appDataRoot = process.env.APPDATA || app.getPath("appData");
  if (appDataRoot) {
    const targetUserData = path.join(appDataRoot, LEGACY_USER_DATA_DIR);
    // Auto-migrate configs from older app profile folders by merging missing files.
    for (const prevDirName of PREVIOUS_USER_DATA_DIRS) {
      const prevUserData = path.join(appDataRoot, prevDirName);
      if (dirHasFiles(prevUserData)) {
        copyDirRecursive(prevUserData, targetUserData);
      }
    }
    app.setPath("userData", targetUserData);
  }
} catch (_) {}

const BACKEND_HOST = process.env.TRUSTNODE_BACKEND_HOST || "127.0.0.1";
const BACKEND_PORT = Number(process.env.TRUSTNODE_BACKEND_PORT || "8000");
const BACKEND_HEALTH_PATH = "/api/health";
const UI_SOURCE_FILE = "ui-source.json";
let currentBackendHost = BACKEND_HOST;
let currentBackendPort = BACKEND_PORT;
let currentOverlayTheme = "dark";

// Pin the backend's writable data dir to a predictable per-user location so the
// portable / installed builds behave identically on a fresh Windows profile.
// IMPORTANT: existing installs already store data under ~/.trustnode_edge/data
// (the backend's historical default). If that dir exists and is populated we
// must keep using it — switching paths would orphan the historian DB, license
// state, gateway configs and dashboards.
function resolveBackendDataDir() {
  // Operator 2026-06-18: the workspace detector (workspace_detector.js)
  // runs BEFORE the backend spawn and writes its choice here. When set,
  // it's the authoritative source — overrides every legacy auto-detect.
  if (chosenWorkspaceDataDir) return chosenWorkspaceDataDir;
  if (process.env.TRUSTNODE_DATA_DIR) return process.env.TRUSTNODE_DATA_DIR;
  // Fallback path retained so launches that bypass the detector (dev mode,
  // TRUSTNODE_BACKEND_CMD, harness scripts) still locate data sensibly.
  const legacyDir = path.join(app.getPath("home"), ".trustnode_edge", "data");
  try {
    if (fs.existsSync(legacyDir)) {
      const entries = fs.readdirSync(legacyDir);
      if (entries.length > 0) return legacyDir;
    }
  } catch (_) {}
  if (process.platform === "win32") {
    const localAppData = process.env.LOCALAPPDATA || path.join(process.env.USERPROFILE || "", "AppData", "Local");
    if (localAppData) return path.join(localAppData, "TrustNode", "data");
  }
  return legacyDir;
}

// 2026-10-22: the installer creates %ProgramData%\TrustNode\edge with
// "Authenticated Users:(OI)(CI)RX" ON PURPOSE - a customer's ordinary user
// must not be able to open the SQLite and edit licence flags. But the app RUNS
// as that user, and on a machine with NO previous install the workspace
// detector picks exactly that directory and we hand it to the backend as
// TRUSTNODE_DATA_DIR.
//
// app_store._resolve_db_path has a fallback for this, but it is gated on the
// variable being UNSET, so it never fired here. The process then died at
// IMPORT - TelemetryService writes collector_instance_id.txt in its
// constructor - with PermissionError and exit code 1, before anything could
// serve /api/health. That is "the backend did not start" on a new customer
// PC, while the portable (which never creates that directory) worked fine.
//
// Checking here fixes every consumer at once - telemetry, app store, auth
// store, reports - instead of each one discovering it separately.
//
// fs.accessSync reports the read-only ATTRIBUTE on Windows, not the ACL, and
// answers "writable" for a directory that refuses every write. The only
// honest test is to write a file.
function dirIsWritable(dir) {
  if (!dir) return false;
  const probe = path.join(dir, `.tn-write-probe-${process.pid}`);
  try {
    fs.writeFileSync(probe, "probe");
    fs.unlinkSync(probe);
    return true;
  } catch (_) {
    return false;
  }
}

function ensureWritableDataDir(dir) {
  if (dirIsWritable(dir)) return dir;
  const fallback = path.join(app.getPath("home"), ".trustnode_edge", "data");
  try { fs.mkdirSync(fallback, { recursive: true }); } catch (_) {}
  if (dirIsWritable(fallback)) {
    logBackend(`data dir ${dir} is not writable by this user (installer ACL); using ${fallback} instead`);
    chosenWorkspaceDataDir = fallback;
    // 2026-11-03: remember it. Unpersisted, the next launch found no store in
    // the chosen dir, detected yesterday's store in the fallback, and showed
    // the "workspace detected" dialog - whose second button renames the live
    // database - on every new PC's second start.
    try { workspaceDetector.writePersistedChoice(app.getPath("userData"), fallback); } catch (_) {}
    return fallback;
  }
  logBackend(`WARNING: neither ${dir} nor ${fallback} is writable - the backend cannot store anything`);
  return dir;
}

function ensureBackendDataDir(dir) {
  try {
    fs.mkdirSync(dir, { recursive: true });
    return true;
  } catch (err) {
    logBackend(`Failed to create backend data dir ${dir}: ${String(err)}`);
    return false;
  }
}

function resolveOverlayPalette(mode) {
  const m = String(mode || "").toLowerCase() === "light" ? "light" : "dark";
  if (m === "light") {
    return { mode: m, color: "#fcfcfc", symbolColor: "#111111", height: 32 };
  }
  return { mode: m, color: "#111111", symbolColor: "#fcfcfc", height: 32 };
}

function applyOverlayTheme(modeOrPalette) {
  if (!mainWindow || mainWindow.isDestroyed()) return false;
  const palette =
    modeOrPalette && typeof modeOrPalette === "object" && modeOrPalette.color
      ? {
          mode: String(modeOrPalette.mode || currentOverlayTheme || "dark"),
          color: String(modeOrPalette.color),
          symbolColor: String(modeOrPalette.symbolColor || "#fcfcfc"),
          height: Number.isFinite(Number(modeOrPalette.height)) ? Number(modeOrPalette.height) : 32
        }
      : resolveOverlayPalette(modeOrPalette || currentOverlayTheme);
  currentOverlayTheme = palette.mode === "light" ? "light" : "dark";
  try {
    mainWindow.setTitleBarOverlay({
      color: palette.color,
      symbolColor: palette.symbolColor,
      height: Math.max(28, Math.min(40, Number(palette.height) || 32))
    });
    return true;
  } catch (err) {
    logBackend(`Failed to apply overlay theme: ${String(err)}`);
    return false;
  }
}

// Operator 2026-06-23: rotating backend.log. The previous unbounded
// fs.appendFileSync grew to 1.58 GB and was the proximate cause of an
// 18-hour collection outage — every Python stdout line blocked the
// Electron main loop while the OS appended to the giant file, which
// in turn blocked uvicorn's worker (because backpressure across the
// stdout pipe stalls the writer). We now:
//   1. Cap the live log at LOG_MAX_BYTES (25 MB).
//   2. On overflow, rotate backend.log -> backend.log.1, keeping 4
//      historic files for postmortems.
//   3. Use synchronous I/O for now (lockless, same shape as before)
//      but bounded — at 25 MB, an append is microseconds, not seconds.
const LOG_MAX_BYTES = 25 * 1024 * 1024;
const LOG_KEEP_FILES = 4;
let _logSizeCache = -1;

function _rotateBackendLog(logFile) {
  // backend.log.4 (oldest) is dropped; .3 -> .4 ... .1 -> .2; current -> .1.
  for (let i = LOG_KEEP_FILES; i >= 1; i--) {
    const src = i === 1 ? logFile : `${logFile}.${i - 1}`;
    const dst = `${logFile}.${i}`;
    try {
      if (fs.existsSync(dst)) fs.unlinkSync(dst);
    } catch (_) {}
    try {
      if (fs.existsSync(src)) fs.renameSync(src, dst);
    } catch (_) {}
  }
  _logSizeCache = 0;
}

function logBackend(msg) {
  const line = `[${new Date().toISOString()}] ${msg}`;
  // 2026-10-22: until boot completes, mirror into boot-error.log as well.
  // These two logs used to tell separate halves of the same story:
  // boot-error.log stopped at the workspace detector and everything that
  // explains a startup - splash, backend spawn, health - went only to
  // backend.log under app.getPath("userData"). On a machine that fails
  // early that directory may not exist yet, so the one file an operator is
  // told to send contained nothing useful. Boot is short; the duplication
  // is bounded and stops the moment the app is ready.
  if (bootPhase !== "ready") { try { bootLog(msg); } catch (_) {} }
  backendLogs.push(line);
  if (backendLogs.length > 200) backendLogs.shift();
  try {
    const logFile = path.join(app.getPath("userData"), "backend.log");
    const payload = `${line}\n`;
    // Refresh the cached size occasionally (every ~256 KB written).
    if (_logSizeCache < 0 || (_logSizeCache % 262144) < payload.length) {
      try {
        _logSizeCache = fs.existsSync(logFile) ? fs.statSync(logFile).size : 0;
      } catch (_) {
        _logSizeCache = 0;
      }
    }
    if (_logSizeCache + payload.length > LOG_MAX_BYTES) {
      _rotateBackendLog(logFile);
    }
    fs.appendFileSync(logFile, payload);
    _logSizeCache += payload.length;
  } catch (_) {}
}

function fetchBootProbe(host = currentBackendHost, port = currentBackendPort, timeoutMs = 6000) {
  // Operator 2026-06-25: splash-time health pipeline. Calls the
  // public /api/boot-probe endpoint and resolves to the parsed JSON
  // {ok, devices, databases, cloud, failures} or null on fetch error.
  return new Promise((resolve) => {
    const req = http.get(
      { host, port, path: "/api/boot-probe", timeout: timeoutMs },
      (res) => {
        let body = "";
        res.setEncoding("utf8");
        res.on("data", (chunk) => { body += chunk; });
        res.on("end", () => {
          try {
            const parsed = JSON.parse(body);
            resolve(parsed && typeof parsed === "object" ? parsed : null);
          } catch (_) { resolve(null); }
        });
      },
    );
    req.on("timeout", () => { req.destroy(); resolve(null); });
    req.on("error", () => resolve(null));
  });
}

function checkBackendHealth(host = currentBackendHost, port = currentBackendPort, timeoutMs = 1500) {
  return new Promise((resolve) => {
    const req = http.get(
      {
        host,
        port,
        path: BACKEND_HEALTH_PATH,
        timeout: timeoutMs
      },
      (res) => {
        const ok = res.statusCode && res.statusCode >= 200 && res.statusCode < 300;
        res.resume();
        resolve(Boolean(ok));
      }
    );
    req.on("timeout", () => {
      req.destroy();
      resolve(false);
    });
    req.on("error", () => resolve(false));
  });
}

function checkBackendHealthDetails(host = currentBackendHost, port = currentBackendPort, timeoutMs = 1800) {
  return new Promise((resolve) => {
    const req = http.get(
      {
        host,
        port,
        path: BACKEND_HEALTH_PATH,
        timeout: timeoutMs
      },
      (res) => {
        if (!res.statusCode || res.statusCode < 200 || res.statusCode >= 300) {
          res.resume();
          resolve(null);
          return;
        }
        let body = "";
        res.on("data", (chunk) => {
          body += String(chunk);
        });
        res.on("end", () => {
          try {
            resolve(JSON.parse(body));
          } catch (_) {
            resolve(null);
          }
        });
      }
    );
    req.on("timeout", () => {
      req.destroy();
      resolve(null);
    });
    req.on("error", () => resolve(null));
  });
}

function checkBackendOpenApiCompatibility(host, port, timeoutMs = 2200) {
  return new Promise((resolve) => {
    const req = http.get(
      {
        host,
        port,
        path: "/openapi.json",
        timeout: timeoutMs
      },
      (res) => {
        if (!res.statusCode || res.statusCode < 200 || res.statusCode >= 300) {
          res.resume();
          resolve(false);
          return;
        }
        let body = "";
        res.on("data", (chunk) => {
          body += String(chunk);
        });
        res.on("end", () => {
          const hasCsv = body.includes('"csv_file"');
          const hasTxt = body.includes('"txt_file"');
          const hasDiscoverTags = body.includes('"/api/plc/discover-tags"');
          const hasGatewayStart = body.includes('"/api/plc/gateways/start"');
          const hasGatewayStopAll = body.includes('"/api/plc/gateways/stop-all"');
          resolve(Boolean(hasCsv && hasTxt && hasDiscoverTags && hasGatewayStart && hasGatewayStopAll));
        });
      }
    );
    req.on("timeout", () => {
      req.destroy();
      resolve(false);
    });
    req.on("error", () => resolve(false));
  });
}

async function checkBackendCompatibility(host, port) {
  const details = await checkBackendHealthDetails(host, port, 1700);
  const caps = details?.capabilities || {};
  const healthCapsOk =
    details &&
    details.status === "ok" &&
    caps.database_active_sink === true &&
    caps.database_file_sinks === true &&
    caps.plc_discover_tags === true &&
    caps.plc_multi_gateway === true;
  if (healthCapsOk) return true;
  return await checkBackendOpenApiCompatibility(host, port, 2200);
}

function postStopAllGateways(host = currentBackendHost, port = currentBackendPort, timeoutMs = 1500) {
  return new Promise((resolve) => {
    const req = http.request(
      {
        host,
        port,
        path: "/api/plc/gateways/stop-all",
        method: "POST",
        timeout: timeoutMs,
        headers: { "Content-Type": "application/json" }
      },
      (res) => {
        res.resume();
        resolve(Boolean(res.statusCode && res.statusCode >= 200 && res.statusCode < 300));
      }
    );
    req.on("timeout", () => {
      req.destroy();
      resolve(false);
    });
    req.on("error", () => resolve(false));
    req.end();
  });
}

function checkPortFree(host, port, timeoutMs = 1000) {
  return new Promise((resolve) => {
    const server = net.createServer();
    server.unref();
    const done = (free) => {
      try {
        server.close();
      } catch (_) {}
      resolve(free);
    };
    server.on("error", () => done(false));
    server.listen({ host, port, exclusive: true }, () => done(true));
    setTimeout(() => done(false), timeoutMs);
  });
}

async function resolveBackendTarget() {
  // Operator 2026-06-18 (revert of Phase 4a-1): the port-free-first order
  // turned out to misbehave on machines with a previous TrustNode install:
  // an older trustnode-service.exe leftover from a prior version could be
  // holding port 8000 in a half-dead state where checkPortFree said "busy"
  // but the old backend was no longer responding to /api/health and not
  // identifying as compatible — so the new tray would walk past it to
  // port 8001+, but then the old backend would die, then the new spawn at
  // 8001 would not be what the renderer tried to load. Worse, on the
  // FIRST iteration the brief gap between "old exited" and "new bound"
  // sometimes made the port appear free → new backend spawned at 8000 but
  // fought against the legacy app_store SQLite file lock.
  //
  // Going back to the original order (health-check first, then port-free)
  // gives the system a proper chance to identify and reuse a running
  // compatible backend. We pay an extra ~1.2s in the cold-boot case where
  // nothing is on the port (we noticed this and shipped 4a-1 to fix it),
  // but correctness on existing installs is non-negotiable. Phase 4a-2
  // and 4a-3 still buy us most of the boot speedup.
  const maxPortsToTry = 10;
  for (let i = 0; i < maxPortsToTry; i += 1) {
    const port = BACKEND_PORT + i;
    const alive = await checkBackendHealth(BACKEND_HOST, port, 1200);
    if (alive) {
      const compatible = await checkBackendCompatibility(BACKEND_HOST, port);
      if (compatible) {
        logBackend(`Backend already running at http://${BACKEND_HOST}:${port}; reusing compatible process.`);
        return { host: BACKEND_HOST, port, reuse: true };
      }
      logBackend(`Backend already running at http://${BACKEND_HOST}:${port} but not compatible; reserving this port.`);
      continue;
    }
    const free = await checkPortFree(BACKEND_HOST, port, 800);
    if (free) return { host: BACKEND_HOST, port, reuse: false };
  }
  return { host: BACKEND_HOST, port: BACKEND_PORT, reuse: false };
}

async function findCompatibleRunningBackend() {
  const maxPortsToTry = 10;
  for (let i = 0; i < maxPortsToTry; i += 1) {
    const port = BACKEND_PORT + i;
    const alive = await checkBackendHealth(BACKEND_HOST, port, 1000);
    if (!alive) continue;
    const compatible = await checkBackendCompatibility(BACKEND_HOST, port);
    if (compatible) return { host: BACKEND_HOST, port };
  }
  return null;
}

function killBackendImageNamesWindows() {
  if (process.platform !== "win32") return;
  const imageNames = ["trustnode-service.exe", "backend.exe"];
  for (const imageName of imageNames) {
    try {
      // Synchronous so before-quit actually finishes the kill before
      // Electron tears the process down. Async spawn was racing the
      // event loop shutdown and leaving zombies behind.
      execFileSync("taskkill.exe", ["/IM", imageName, "/T", "/F"], {
        windowsHide: true,
        stdio: ["ignore", "ignore", "ignore"],
        timeout: 3000,
      });
    } catch (_) {}
  }
}

// Operator 2026-06-23 (Item 3): supervisor-level auto-restart state.
// Tracks recent crash times so a backend that crashes in a tight loop
// gets exponentially longer waits before each next spawn attempt.
// `quitting` is set to true on before-quit so the respawn helper
// doesn't fight a deliberate shutdown. The flag was referenced at
// three places earlier in the file without ever being declared —
// `if (quitting)` was always falsy. This is the real declaration.
let quitting = false;
const recentCrashTimes = [];
const CRASH_BURST_WINDOW_MS = 60_000;
const CRASH_BURST_THRESHOLD = 5;

async function respawnBackendWithBackoff(lastExitCode) {
  if (quitting) return;
  const now = Date.now();
  recentCrashTimes.push(now);
  while (recentCrashTimes.length && (now - recentCrashTimes[0]) > CRASH_BURST_WINDOW_MS) {
    recentCrashTimes.shift();
  }
  const crashesInWindow = recentCrashTimes.length;
  // 2s for the first, 4s, 8s, 16s, then 30s cap.
  let delayMs;
  if (crashesInWindow >= CRASH_BURST_THRESHOLD) {
    delayMs = 30_000;
    logBackend(
      `BACKEND CRASH-LOOP: ${crashesInWindow} crashes in ${CRASH_BURST_WINDOW_MS / 1000}s; ` +
      `waiting ${delayMs / 1000}s before next respawn attempt (lastExitCode=${lastExitCode}).`
    );
  } else {
    delayMs = Math.min(2000 * Math.pow(2, crashesInWindow - 1), 30_000);
    logBackend(
      `BACKEND CRASHED (exit=${lastExitCode}). Respawning in ${delayMs / 1000}s ` +
      `(attempt ${crashesInWindow} this minute).`
    );
  }
  await new Promise((r) => setTimeout(r, delayMs));
  if (quitting) return;
  try {
    await startBackend();
    logBackend("Backend respawned by supervisor.");
  } catch (err) {
    logBackend(`Backend respawn FAILED: ${String(err)}`);
    // Try again on next failed exit; the spawn helper itself will
    // re-trigger the on("exit") handler if it dies again.
  }
}

function startBackend() {
  if (backendStartPromise) return backendStartPromise;
  backendStartPromise = startBackendOnce().finally(() => { backendStartPromise = null; });
  return backendStartPromise;
}

// True once the app is shutting down or the boot was aborted: nothing may be
// started any more. On 2026-12-05 a supervisor restart that began just before
// the user closed the splash finished AFTER the teardown and left a backend
// (pid 2420) running with no app around it.
function backendStartsForbidden() {
  return quitting || app.isQuiting || bootPhase === "aborted";
}

async function startBackendOnce() {
  if (backendProc) return;
  if (backendStartsForbidden()) return;

  const target = await resolveBackendTarget();
  currentBackendHost = target.host;
  currentBackendPort = target.port;

  if (target.reuse) {
    ownsBackendProcess = false;
    logBackend(`Reusing running backend at http://${currentBackendHost}:${currentBackendPort}`);
    try {
      await postStopAllGateways(currentBackendHost, currentBackendPort, 1500);
      logBackend("Sent stop-all to reused backend on startup.");
    } catch (_) {}
    return;
  }

  // Pre-spawn port check: if the target port is bound by an unowned
  // process (e.g. a zombie trustnode-service.exe from a previous
  // crash, or a Python dev server left behind), clear it. We already
  // ran sweepStaleBackend() at boot, but that's name-based and misses
  // renamed/wrapped processes — netstat-by-port catches whatever is
  // actually holding the socket.
  if (process.platform === "win32") {
    const bound = await isPortBoundSync(currentBackendPort, currentBackendHost);
    if (bound) {
      const pids = findPidsListeningOnPort(currentBackendPort);
      logBackend(`Port ${currentBackendPort} busy at spawn; pids=${pids.join(",") || "?"}; killing`);
      killPidsHard(pids);
      // Wait up to 3s for the OS to actually release the socket.
      for (let i = 0; i < 30; i++) {
        await new Promise((r) => setTimeout(r, 100));
        if (!(await isPortBoundSync(currentBackendPort, currentBackendHost))) break;
      }
      const stillBound = await isPortBoundSync(currentBackendPort, currentBackendHost);
      if (stillBound) {
        logBackend(`Port ${currentBackendPort} still bound after kill — backend spawn will likely fail`);
        try {
          dialog.showMessageBox({
            type: "warning",
            title: "TrustNode port is busy",
            message: `Port ${currentBackendPort} is still in use after the cleanup attempt.`,
            detail:
              `Another process is holding port ${currentBackendPort} and we could not stop it (it may require admin rights).\n\n` +
              `PIDs detected: ${pids.join(", ") || "(unknown)"}\n\n` +
              "Open Task Manager → End Task on those PIDs, then relaunch TrustNode.",
          });
        } catch (_) {}
      } else {
        logBackend(`Port ${currentBackendPort} freed; proceeding with spawn`);
      }
    }
  }

  backendExited = false;
  backendExitCode = null;

  let dataDir = resolveBackendDataDir();
  ensureBackendDataDir(dataDir);
  // Never hand the backend a directory it cannot write; see ensureWritableDataDir.
  dataDir = ensureWritableDataDir(dataDir);
  // Load .env so TRUSTNODE_SUPABASE_*, TRUSTNODE_CLOUD_DB_*, etc. land
  // in the spawned backend's environment. Without this the Lite user
  // mirror (and the historian cloud sync, in cloud-only installs)
  // silently no-op because the env vars are missing. Search order:
  //   - TRUSTNODE_ENV_FILE if already set in process.env
  //   - %LOCALAPPDATA%/TrustNode/.env (operator-installable location)
  //   - next to the executable (portable/installer drop point)
  //   - source tree (dev: <repo>/Trustnode_edge_app/.env)
  const dotenvVars = {};
  const tried = new Set();
  const dotenvCandidates = [];
  if (process.env.TRUSTNODE_ENV_FILE) {
    dotenvCandidates.push(process.env.TRUSTNODE_ENV_FILE);
  }
  try {
    const localAppData = process.env.LOCALAPPDATA
      || path.join(process.env.USERPROFILE || "", "AppData", "Local");
    if (localAppData) {
      dotenvCandidates.push(path.join(localAppData, "TrustNode", ".env"));
    }
  } catch (_) {}
  try {
    const exeDir = path.dirname(process.execPath);
    dotenvCandidates.push(path.join(exeDir, ".env"));
    dotenvCandidates.push(path.join(exeDir, "..", ".env"));
    dotenvCandidates.push(path.join(exeDir, "..", "..", ".env"));
  } catch (_) {}
  try {
    // Dev tree: main.js sits in desktop/, .env lives one level up.
    dotenvCandidates.push(path.join(__dirname, "..", ".env"));
  } catch (_) {}
  for (const candidate of dotenvCandidates) {
    if (!candidate) continue;
    let resolved;
    try { resolved = path.resolve(candidate); } catch (_) { continue; }
    if (tried.has(resolved)) continue;
    tried.add(resolved);
    if (!fs.existsSync(resolved)) continue;
    try {
      const raw = fs.readFileSync(resolved, "utf-8");
      for (const line of raw.split(/\r?\n/)) {
        const trimmed = line.trim();
        if (!trimmed || trimmed.startsWith("#") || !trimmed.includes("=")) continue;
        const eq = trimmed.indexOf("=");
        const key = trimmed.slice(0, eq).trim();
        let value = trimmed.slice(eq + 1).trim();
        if ((value.startsWith('"') && value.endsWith('"')) ||
            (value.startsWith("'") && value.endsWith("'"))) {
          value = value.slice(1, -1);
        }
        if (key) dotenvVars[key] = value;
      }
      logBackend(`Loaded .env from ${resolved} (${Object.keys(dotenvVars).length} keys)`);
      break;
    } catch (err) {
      logBackend(`.env read failed at ${resolved}: ${err.message}`);
    }
  }
  // Real OS env wins over .env so operators can override per-launch.
  // Operator 2026-07-08: default the TrustNode Intelligence module ON for the
  // desktop app so the SHIPPED build behaves like a single production build for
  // every customer (access is still license-gated in the backend — routes 404
  // when the license lacks the module). Only skip if the operator/.env/OS env
  // has explicitly set TRUSTNODE_INTELLIGENCE (their value wins via the spreads
  // above being overridden below only when unset).
  const _intelExplicit = String(
    process.env.TRUSTNODE_INTELLIGENCE ?? dotenvVars.TRUSTNODE_INTELLIGENCE ?? ""
  ).trim();
  const sharedEnv = {
    ...dotenvVars,
    ...process.env,
    // Default on; a real OS/.env value (set above) is preserved because we only
    // fill in the default when nothing explicit was provided.
    TRUSTNODE_INTELLIGENCE: _intelExplicit || "on",
    TRUSTNODE_HOST: currentBackendHost,
    TRUSTNODE_PORT: String(currentBackendPort),
    TRUSTNODE_DATA_DIR: dataDir,
    // Operator 2026-08-21 (NO-ORPHANS): the backend watches this PID and exits
    // the instant Electron dies (force-kill, crash, aborted boot).
    TRUSTNODE_PARENT_PID: String(process.pid)
  };

  // The awaits above (port probes) take seconds; the app may have started
  // closing meanwhile, or another start may have won. Check again right here.
  if (backendStartsForbidden()) {
    logBackend("Backend start cancelled: the app is closing.");
    return;
  }
  if (backendProc) return;

  backendBootState = "";
  if (process.env.TRUSTNODE_BACKEND_CMD) {
    backendProc = spawn(process.env.TRUSTNODE_BACKEND_CMD, {
      shell: true,
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
      env: sharedEnv
    });
  } else if (app.isPackaged) {
    const backendExe = path.join(process.resourcesPath, "backend", BACKEND_EXE_NAME);
    if (!fs.existsSync(backendExe)) {
      logBackend(`Backend executable not found: ${backendExe}`);
      return;
    }
    backendProc = spawn(backendExe, [], {
      cwd: path.dirname(backendExe),
      windowsHide: true,
      stdio: ["ignore", "pipe", "pipe"],
      env: sharedEnv
    });
  } else {
    const backendCwd = path.resolve(__dirname, "../backend");
    backendProc = spawn("python", ["-m", "app"], {
      cwd: backendCwd,
      shell: true,
      stdio: ["ignore", "pipe", "pipe"],
      env: sharedEnv
    });
  }
  ownsBackendProcess = true;
  backendSpawnAtMs = Date.now();
  logBackend(`Backend spawned pid=${backendProc?.pid ?? "?"} target=http://${currentBackendHost}:${currentBackendPort}`);

  backendProc.stdout?.on("data", (chunk) => {
    const text = String(chunk);
    logBackend(`STDOUT ${text.trim()}`);
    const states = text.match(/\[trustnode\]\[boot\] state: [^\r\n]*/g);
    if (states && states.length) {
      backendBootState = states[states.length - 1].replace("[trustnode][boot] state: ", "").trim();
    }
  });
  backendProc.stderr?.on("data", (chunk) => {
    logBackend(`STDERR ${String(chunk).trim()}`);
  });

  // Capture THIS child, so its exit cannot be mistaken for the current one.
  //
  // 2026-09-03: the handler used the shared `backendProc` variable, so when a
  // previous backend's exit event arrived AFTER a new one had been spawned, it
  // set backendExited, nulled the live child and ran the crash path - against
  // a process that was perfectly healthy. Observed on the operator's machine:
  // "Backend spawned pid=32644 / Backend exited with code 1 / BACKEND CRASHED
  // / Respawning" while 32644 was alive and serving port 8000. The respawn
  // produced a SECOND backend, and the two fought over the power meter's
  // single Modbus TCP connection - which is what "Device Fails at startup,
  // and I have to start it manually" actually was.
  const thisProc = backendProc;
  backendProc.on("exit", (code) => {
    if (deliberatelyStoppedProcs.has(thisProc)) {
      // We stopped it (Retry, Restart Backend, quit). taskkill /F always ends
      // with code 1, which used to read as a crash and start ANOTHER backend.
      logBackend(`Backend pid=${thisProc?.pid ?? "?"} stopped as requested (code ${code ?? "null"})`);
      if (backendProc === thisProc) backendProc = null;
      return;
    }
    if (backendProc && backendProc !== thisProc) {
      // A superseded child exiting is expected and is NOT a crash.
      logBackend(`Ignoring exit (code=${code ?? "null"}) from superseded backend `
        + `pid=${thisProc?.pid ?? "?"}; current pid=${backendProc?.pid ?? "?"} is live`);
      return;
    }
    backendExited = true;
    backendExitCode = code ?? null;
    logBackend(`Backend exited with code ${code ?? "null"}`);
    backendProc = null;
    if (code && code !== 0) {
      // Operator 2026-06-23 (Item 3): auto-respawn on non-zero exit
      // with exponential backoff. Previously this only tried to
      // *attach* to an already-running compatible backend — useful
      // when the EXE detected a port conflict, but useless after a
      // genuine crash (segfault, OOM, uncaught exception) where no
      // sibling exists. Now we first probe for a sibling (same as
      // before, preserving the singleton-attach behavior); if none
      // is found, we respawn the backend. Restarts are capped via
      // recentCrashTimes — a burst (e.g. 5 crashes in 60s) means
      // something is fundamentally broken and respawning will keep
      // restarting forever; back off harder.
      setTimeout(async () => {
        if (backendStartsForbidden()) return;
        // During boot the splash owns restarts: it shows the exit and offers
        // "Try again". Respawning here as well made two owners for one job.
        if (bootPhase !== "ready") return;
        const running = await findCompatibleRunningBackend();
        if (running) {
          currentBackendHost = running.host;
          currentBackendPort = running.port;
          backendExited = false;
          backendExitCode = null;
          ownsBackendProcess = false;
          logBackend(`Attached to compatible running backend at http://${currentBackendHost}:${currentBackendPort} after local exit.`);
          return;
        }
        await respawnBackendWithBackoff(code);
      }, 350);
    }
  });

  backendProc.on("error", (err) => {
    logBackend(`Backend process spawn error: ${String(err)}`);
  });
}

function stopBackend() {
  if (!backendProc || !ownsBackendProcess) return;
  const pid = backendProc.pid;
  deliberatelyStoppedProcs.add(backendProc);
  try {
    if (process.platform === "win32" && pid) {
      // Synchronous so before-quit actually waits for the tree to die
      // (the async spawn() variant would race the process exit).
      try {
        execFileSync("taskkill.exe", ["/PID", String(pid), "/T", "/F"], {
          windowsHide: true,
          stdio: ["ignore", "ignore", "ignore"],
          timeout: 3000,
        });
      } catch (_) {
        // Fallback to async — better than nothing if execFileSync was blocked.
        try { spawn("taskkill", ["/PID", String(pid), "/T", "/F"], { windowsHide: true, stdio: "ignore" }); } catch (_) {}
      }
    } else {
      backendProc.kill("SIGTERM");
    }
  } catch (_) {}
  backendProc = null;
  ownsBackendProcess = false;
}

// Stop the backend AND wait until the process is really gone. Retry and the
// tray's "Restart Backend" used to start the new one at once: on 2026-12-05 the
// old backend lived 12 s past its replacement, both holding the same database.
// Resolves { stopped, pid }; stopped=false means it is still running (for
// example a process started with administrator rights that we may not end).
async function stopBackendAndWait(timeoutMs = 15000) {
  const proc = backendProc;
  if (!proc || !ownsBackendProcess) return { stopped: true, pid: null };
  const pid = proc.pid;
  const alreadyGone = proc.exitCode !== null || proc.signalCode !== null;
  const exited = alreadyGone
    ? Promise.resolve(true)
    : new Promise((resolve) => proc.once("exit", () => resolve(true)));
  stopBackend();
  const stopped = await Promise.race([
    exited,
    new Promise((resolve) => setTimeout(() => resolve(false), timeoutMs)),
  ]);
  if (!stopped) {
    logBackend(`Backend pid=${pid} was still running ${Math.round(timeoutMs / 1000)} s after the stop request.`);
  }
  return { stopped, pid };
}

// What the backend is doing right now, in the operator's words.
function describeBootState() {
  const s = String(backendBootState || "");
  if (/instantiating AppStore/i.test(s)) return "Opening the database";
  return "Starting the service";
}

function formatElapsed(ms) {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 60) return `${s} s`;
  return `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, "0")} s`;
}

// PIDs of every running trustnode-service.exe, whoever started it. tasklist
// lists processes of other users and of elevated sessions too, which is what
// a failed taskkill cannot tell us.
function listRunningBackendPids() {
  if (process.platform !== "win32") return [];
  try {
    const out = execFileSync("tasklist.exe", ["/FI", `IMAGENAME eq ${BACKEND_EXE_NAME}`, "/FO", "CSV", "/NH"], {
      encoding: "utf8",
      timeout: 5000,
      windowsHide: true,
    });
    const pids = [];
    for (const line of out.split(/\r?\n/)) {
      const m = line.match(/^"[^"]+","(\d+)"/);
      if (m) pids.push(Number(m[1]));
    }
    return pids;
  } catch (_) {
    return [];
  }
}

// 2026-12-06: before starting a backend, make sure no earlier one survived.
// The launch sweep is a blind taskkill: it cannot end a service started with
// administrator rights, and it said nothing when it failed. A survivor holds
// the database, so the new backend sat in "Opening the database" until the
// splash gave up - which the operator saw as "TrustNode does not start any
// more". Now the survivor is named, with what to do about it.
async function ensureNoStaleBackend() {
  if (process.platform !== "win32" || !app.isPackaged) return;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  for (;;) {
    let pids = listRunningBackendPids();
    for (let i = 0; pids.length && i < 10; i += 1) {
      await sleep(500);  // a swept process can take a moment to exit
      pids = listRunningBackendPids();
    }
    if (pids.length) {
      killPidsHard(pids);
      await sleep(1000);
      pids = listRunningBackendPids();
    }
    if (!pids.length) return;
    logBackend(`An earlier TrustNode service is still running and could not be stopped: pids=${pids.join(",")}`);
    updateSplashStatus("An earlier TrustNode service is still running");
    let response = 1;
    try {
      const opts = {
        type: "warning",
        title: "An earlier TrustNode service is still running",
        message: `An earlier TrustNode service (process ${pids.join(", ")}) is still running, and TrustNode could not stop it.`,
        detail: "It was probably started with administrator rights. While it runs it holds the database, "
          + "so a new start would only wait for it.\n\n"
          + "To fix it: open Task Manager > Details, select trustnode-service.exe and choose End task "
          + "(administrator rights may be needed), or restart the computer. Then press Check again.",
        buttons: ["Check again", "Start anyway", "Quit"],
        defaultId: 0,
        cancelId: 2,
        noLink: true,
      };
      const parent = splashWindow && !splashWindow.isDestroyed() ? splashWindow : null;
      response = (parent ? await dialog.showMessageBox(parent, opts) : await dialog.showMessageBox(opts)).response;
    } catch (_) { response = 1; }
    if (response === 0) continue;
    if (response === 1) {
      logBackend(`Starting anyway with an earlier service still running (pids=${pids.join(",")}).`);
      return;
    }
    abortBoot("quit: an earlier TrustNode service could not be stopped", 0);
    return;
  }
}

// Operator 2026-06-24 (cleanup pass): removed the external watchdog
// sidecar. The in-process worker watchdog (with the dispose-in-
// to_thread fix) handles real stalls. The sidecar layer added
// startup latency, false-killed an idle backend on its
// heartbeat-staleness rule, and introduced a circular-import bug
// in the heartbeat hook. Net: more complexity than reliability.

function getUiSourceConfig() {
  const userConfigPath = path.join(app.getPath("userData"), UI_SOURCE_FILE);
  const bundledConfigPath = path.join(process.resourcesPath || __dirname, UI_SOURCE_FILE);
  const defaultConfig = {
    mode: "local",
    remoteUrl: "",
    localPath: ""
  };

  try {
    if (fs.existsSync(userConfigPath)) {
      const userConfig = JSON.parse(fs.readFileSync(userConfigPath, "utf8"));
      return { ...defaultConfig, ...userConfig };
    }
  } catch (err) {
    logBackend(`Invalid user UI config: ${err}`);
  }

  try {
    if (fs.existsSync(bundledConfigPath)) {
      const bundledConfig = JSON.parse(fs.readFileSync(bundledConfigPath, "utf8"));
      return { ...defaultConfig, ...bundledConfig };
    }
  } catch (err) {
    logBackend(`Invalid bundled UI config: ${err}`);
  }

  return defaultConfig;
}

function withBackendParam(url, backendUrl) {
  try {
    const parsed = new URL(url);
    if (!parsed.searchParams.get("backendUrl")) {
      parsed.searchParams.set("backendUrl", backendUrl);
    }
    return parsed.toString();
  } catch {
    return url;
  }
}

// ---------------------------------------------------------------------------
// Splash screen — shown the moment the user double-clicks the EXE, before
// the (slow) backend boot and the (large) frontend bundle load. Without
// this the user sees nothing for 5-20 s on a cold start, especially on
// SmartScreen-scanning fresh installs. The splash is a frameless 420×340
// window that:
//   * Displays the TrustNode logo + product name immediately.
//   * Shows a status line we update via IPC as the backend transitions
//     "Starting backend…" → "Waiting for service…" → "Loading UI…".
//   * Auto-closes the moment the main window's ready-to-show fires.
// ---------------------------------------------------------------------------
// Inline TrustNode wordmark SVG kept as a hard fallback when the
// bundled brand PNG can't be read for any reason (packaged install
// missing the extraResource, dev run without assets present, etc.).
// Coloured to match the in-app brand mark.
const SPLASH_LOGO_SVG = `
  <svg viewBox="0 0 64 64" width="64" height="64" xmlns="http://www.w3.org/2000/svg">
    <defs>
      <linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0%" stop-color="#14a89a"/>
        <stop offset="100%" stop-color="#0d5b54"/>
      </linearGradient>
    </defs>
    <rect x="6" y="6" width="52" height="52" rx="12" fill="url(#g)"/>
    <path d="M19 38 L29 28 L37 36 L46 22" stroke="#fff" stroke-width="3"
      stroke-linecap="round" stroke-linejoin="round" fill="none"/>
    <circle cx="29" cy="28" r="2.6" fill="#fff"/>
    <circle cx="37" cy="36" r="2.6" fill="#fff"/>
    <circle cx="46" cy="22" r="2.6" fill="#fff"/>
  </svg>
`;

function readSplashBrandDataUri() {
  // Use the official brand PNG that ships alongside the app icon.
  // Bundled via electron-builder extraResources (see package.json).
  try {
    const brandPath = app.isPackaged
      ? path.join(process.resourcesPath, "trustnode_brand.png")
      : path.resolve(__dirname, "assets", "trustnode_brand.png");
    if (!fs.existsSync(brandPath)) return "";
    const buf = fs.readFileSync(brandPath);
    return `data:image/png;base64,${buf.toString("base64")}`;
  } catch (_) {
    return "";
  }
}

function buildSplashHtml() {
  const version = (() => { try { return app.getVersion(); } catch (_) { return "0.1.0"; } })();
  const brandUri = readSplashBrandDataUri();
  // Use the real brand mark when available; fall back to the inline
  // SVG so the splash always shows something even if the resource
  // path resolution fails.
  const brandMark = brandUri
    ? `<img src="${brandUri}" alt="TrustNode" />`
    : SPLASH_LOGO_SVG;
  // SAFE escaping: no template substitution attacks possible here, but
  // keep braces literal in the CSS by not using ${...} for them.
  return `<!doctype html>
<html><head><meta charset="utf-8"/><title>TrustNode</title>
<style>
  * { box-sizing: border-box; -webkit-user-select: none; user-select: none; }
  html, body { margin: 0; padding: 0; height: 100%; width: 100%;
    font-family: 'Segoe UI', Roboto, sans-serif; color: #0f172a;
    background: linear-gradient(160deg, #f6f8fb 0%, #ffffff 60%, #e9f1f0 100%);
    overflow: hidden; }
  .stage { display: flex; flex-direction: column; align-items: center;
    justify-content: center; height: 100%; padding: 18px 24px; gap: 14px;
    -webkit-app-region: drag; position: relative; }
  .logo { width: 220px; height: 110px; display: flex;
    align-items: center; justify-content: center; }
  .logo img { max-width: 100%; max-height: 100%; object-fit: contain; }
  .logo svg { width: 96px; height: 96px; }
  .status { font-size: 12px; color: #475569; margin-top: 2px;
    min-height: 16px; text-align: center; max-width: 380px; }
  .bar { width: 220px; height: 3px; border-radius: 999px;
    background: rgba(15,23,42,0.08); overflow: hidden; position: relative; }
  .bar.hidden { display: none; }
  .bar::after { content: ""; position: absolute; left: -40%; top: 0;
    width: 40%; height: 100%; border-radius: 999px;
    background: linear-gradient(90deg, transparent, #14a89a, transparent);
    animation: slide 1.4s ease-in-out infinite; }
  @keyframes slide { 0% { left: -40%; } 100% { left: 100%; } }
  .fail-box { display: none; max-width: 420px; max-height: 140px;
    overflow-y: auto; padding: 8px 12px; background: rgba(220,38,38,0.06);
    border: 1px solid rgba(220,38,38,0.25); border-radius: 6px;
    font-size: 11px; color: #b91c1c; text-align: left;
    -webkit-app-region: no-drag; }
  .fail-box.visible { display: block; }
  .fail-box.info { background: rgba(20,168,154,0.07);
    border-color: rgba(20,168,154,0.35); color: #0f3f3a; }
  .fail-row { margin: 2px 0; }
  .actions { display: none; gap: 12px; margin-top: 4px;
    -webkit-app-region: no-drag; }
  .actions.visible { display: flex; }
  .btn { padding: 6px 16px; border-radius: 5px; border: 1px solid transparent;
    font-size: 12px; font-weight: 500; cursor: pointer;
    transition: background 0.15s; }
  .btn-primary { background: #14a89a; color: #fff; }
  .btn-primary:hover { background: #0f8c80; }
  .btn-secondary { background: rgba(15,23,42,0.06); color: #0f172a;
    border-color: rgba(15,23,42,0.12); }
  .btn-secondary:hover { background: rgba(15,23,42,0.10); }
  .footer { position: absolute; bottom: 10px; left: 0; right: 0;
    text-align: center; font-size: 10px; color: #94a3b8;
    letter-spacing: 0.08em; }
</style>
</head><body>
  <div class="stage">
    <div class="logo">${brandMark}</div>
    <div class="bar" id="bar"></div>
    <div class="status" id="status">Starting up…</div>
    <div class="fail-box" id="failbox"></div>
    <div class="actions" id="actions">
      <button class="btn btn-primary" id="btnRetry">Retry</button>
      <button class="btn btn-secondary" id="btnSkip">Skip</button>
    </div>
    <div class="footer">v${version}</div>
  </div>
  <script>
    function bind() {
      if (window.electronAPI && window.electronAPI.onSplashStatus) {
        window.electronAPI.onSplashStatus(function(msg) {
          var el = document.getElementById('status');
          if (el && typeof msg === 'string') el.textContent = msg;
        });
      }
      if (window.electronAPI && window.electronAPI.onSplashFailures) {
        window.electronAPI.onSplashFailures(function(payload) {
          var box = document.getElementById('failbox');
          var act = document.getElementById('actions');
          var bar = document.getElementById('bar');
          if (!box || !act) return;
          var failures = (payload && payload.failures) || [];
          if (failures.length === 0) {
            box.classList.remove('visible');
            act.classList.remove('visible');
            bar.classList.remove('hidden');
            return;
          }
          box.innerHTML = '';
          var info = payload && payload.tone === 'info';
          if (info) box.classList.add('info'); else box.classList.remove('info');
          for (var i = 0; i < failures.length; i++) {
            var d = document.createElement('div');
            d.className = 'fail-row';
            d.textContent = (info ? '' : '• ') + String(failures[i]);
            box.appendChild(d);
          }
          document.getElementById('btnRetry').textContent = (payload && payload.primaryLabel) || 'Retry';
          document.getElementById('btnSkip').textContent = (payload && payload.secondaryLabel) || 'Skip';
          box.classList.add('visible');
          act.classList.add('visible');
          bar.classList.add('hidden');
        });
      }
      if (!window.electronAPI) { setTimeout(bind, 50); }
    }
    bind();
    document.getElementById('btnRetry').addEventListener('click', function() {
      if (window.electronAPI && window.electronAPI.splashRetry) window.electronAPI.splashRetry();
    });
    document.getElementById('btnSkip').addEventListener('click', function() {
      if (window.electronAPI && window.electronAPI.splashSkip) window.electronAPI.splashSkip();
    });
  </script>
</body></html>`;
}

function createSplashWindow() {
  if (splashWindow && !splashWindow.isDestroyed()) return;
  // Use the same .ico the main window uses so the Windows taskbar
  // shows the TrustNode brand during startup, not the default
  // Electron logo (operator 2026-06-15).
  const splashIconPath = app.isPackaged
    ? path.join(process.resourcesPath, "trustnode_logo.ico")
    : path.resolve(__dirname, "assets", "trustnode_logo.ico");
  try {
    splashWindow = new BrowserWindow({
      // Slightly wider to fit the wordmark brand logo without
      // squeezing the status text underneath.
      width: 480,
      height: 360,
      resizable: false,
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      frame: false,
      transparent: false,
      // Center on the primary display so the user can't miss it even
      // with multi-monitor setups.
      center: true,
      // SHOW IMMEDIATELY — previously we waited for ready-to-show,
      // which on some Windows installs never fired for data: URLs and
      // the splash never appeared. The backgroundColor below paints
      // the gradient base before HTML renders so the user sees the
      // window instantly even if the inline content races to load.
      show: true,
      alwaysOnTop: true,
      skipTaskbar: false,
      backgroundColor: "#f6f8fb",
      title: "TrustNode",
      icon: splashIconPath,
      webPreferences: {
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: false,
        preload: path.join(__dirname, "preload.js"),
      },
    });
    splashWindow.setMenu(null);
    // After the splash is visible, drop alwaysOnTop so the user can
    // alt-tab away normally (e.g. if backend startup hangs and they
    // want to open another app).
    setTimeout(() => {
      try {
        if (splashWindow && !splashWindow.isDestroyed()) {
          splashWindow.setAlwaysOnTop(false);
        }
      } catch (_) {}
    }, 1500);
    splashWindow.loadURL(
      "data:text/html;charset=utf-8," + encodeURIComponent(buildSplashHtml())
    );
    // 2026-12-05, customer edge: the splash was closed ONE second before the
    // backend answered, after four minutes of opening the database, and the
    // next start had to do that work again. Closing during boot still stops
    // everything (no invisible processes), but only once the operator has
    // confirmed it, with the reason in front of them.
    let splashCloseConfirmed = false;
    splashWindow.on("close", (event) => {
      if (bootPhase !== "booting" || splashClosingByApp || splashCloseConfirmed) return;
      event.preventDefault();
      let choice = 1;
      try {
        choice = dialog.showMessageBoxSync(splashWindow, {
          type: "warning",
          title: "TrustNode is still starting",
          message: `TrustNode is still starting (${describeBootState().toLowerCase()}).`,
          detail: "Closing now stops TrustNode, and the next start has to do this work again. "
            + "This can take a few minutes, especially after the computer was switched off without "
            + "closing TrustNode; nothing is wrong and no data is lost.",
          buttons: ["Keep starting", "Close TrustNode"],
          defaultId: 0,
          cancelId: 0,
          noLink: true,
        });
      } catch (_) { choice = 1; }
      if (choice === 1) {
        splashCloseConfirmed = true;
        setImmediate(() => { try { if (splashWindow && !splashWindow.isDestroyed()) splashWindow.close(); } catch (_) {} });
      }
    });
    splashWindow.on("closed", () => {
      splashWindow = null;
      // Operator 2026-08-21 (NO-ORPHANS): the user closing the splash while
      // we are still booting means "stop" — never keep running invisibly.
      if (bootPhase === "booting" && !splashClosingByApp) {
        abortBoot("splash closed by the user during boot", 0);
      }
    });
    logBackend("Splash window created");
    clearFirstWindowPending();
  } catch (err) {
    logBackend(`Splash window failed to create: ${err}`);
    splashWindow = null;
  }
}

function updateSplashStatus(message) {
  if (!splashWindow || splashWindow.isDestroyed() || !splashWindow.webContents) return;
  try {
    splashWindow.webContents.send("splash:status", String(message || ""));
  } catch (_) { /* ignored */ }
}

function closeSplash() {
  if (!splashWindow || splashWindow.isDestroyed()) {
    splashWindow = null;
    return;
  }
  splashClosingByApp = true;
  try {
    splashWindow.close();
  } catch (_) {
    try { splashWindow.destroy(); } catch (__) {}
  }
  splashWindow = null;
}

// ---------------------------------------------------------------- window recovery
// 2026-12-10, reported from existing installations: "after a few hours the
// app window is black and the app has to be restarted". The shell had NO
// handler for its page process or its graphics process going away - Electron
// then leaves a black window and nothing logs or recovers it (Windows had no
// crash record either). Remote Desktop disconnects and sleeping screens are a
// common way to lose the graphics process. Collection runs in the service
// process and is not affected; only the window was. Now:
//   - page process gone  -> logged, page reloaded after 2 s (3 times in 10 min
//                           at most, then a recovery page that retries itself)
//   - page frozen 60 s   -> logged, page process restarted (and reloaded)
//   - graphics process gone -> logged, window repainted; twice in 10 min means
//                           the next launch uses software rendering (the
//                           existing gpu-unsafe marker)
//   - resume / unlock / display change -> repaint
//   - every 10 min       -> one line with the page's memory and CPU, so a
//                           slow leak shows up in backend.log
const _winRecovery = { reloads: [], gpuGone: [], frozenTimer: null, lastAppUrl: "", hooked: false, metricsTimer: null };
const RECOVERY_RETRY_MS = 60 * 1000;

function _countRecent(list, windowMs) {
  const now = Date.now();
  while (list.length && now - list[0] > windowMs) list.shift();
  return list.length;
}

function _recoveryPageHtml() {
  return `<html><body style="font-family:Segoe UI;padding:32px;background:#101216;color:#e5e7eb">
    <h2>The TrustNode window stopped and is restarting</h2>
    <p>Data collection is not affected - it runs in the TrustNode service.</p>
    <p>The window will try again in ${Math.round(RECOVERY_RETRY_MS / 1000)} seconds. The reason is in backend.log ("[window]").</p>
  </body></html>`;
}

function attachWindowRecovery(win) {
  if (!win || win.isDestroyed()) return;
  const wc = win.webContents;

  wc.on("did-finish-load", () => {
    try {
      const url = wc.getURL();
      if (url && !url.startsWith("data:")) _winRecovery.lastAppUrl = url;
    } catch (_) {}
  });

  const reloadPage = (why) => {
    if (!win || win.isDestroyed() || app.isQuiting) return;
    _winRecovery.reloads.push(Date.now());
    if (_countRecent(_winRecovery.reloads, 10 * 60 * 1000) > 3) {
      logBackend(`[window] ${why} - reloaded 3 times in 10 min; showing the recovery page, retrying in ${RECOVERY_RETRY_MS / 1000}s`);
      try { wc.loadURL("data:text/html;charset=utf-8," + encodeURIComponent(_recoveryPageHtml())); } catch (_) {}
      setTimeout(() => {
        if (!win || win.isDestroyed() || app.isQuiting) return;
        _winRecovery.reloads.length = 0;
        try {
          if (_winRecovery.lastAppUrl) wc.loadURL(_winRecovery.lastAppUrl); else wc.reload();
          logBackend("[window] recovery page: retrying the app page");
        } catch (err) {
          logBackend(`[window] retry failed: ${err && err.message || err}`);
        }
      }, RECOVERY_RETRY_MS);
      return;
    }
    logBackend(`[window] ${why} - reloading the page in 2 s (collection continues in the service)`);
    setTimeout(() => {
      if (!win || win.isDestroyed() || app.isQuiting) return;
      try {
        if (_winRecovery.lastAppUrl) wc.loadURL(_winRecovery.lastAppUrl); else wc.reload();
      } catch (err) {
        logBackend(`[window] reload failed: ${err && err.message || err}`);
      }
    }, 2000);
  };

  wc.on("render-process-gone", (_event, details) => {
    const reason = String((details && details.reason) || "unknown");
    const code = details && details.exitCode;
    logBackend(`[window] page process gone: reason=${reason} exitCode=${code}`);
    if (reason === "clean-exit" || app.isQuiting) return;
    reloadPage(`page process ${reason}`);
  });

  wc.on("unresponsive", () => {
    logBackend("[window] page unresponsive");
    if (_winRecovery.frozenTimer) return;
    _winRecovery.frozenTimer = setTimeout(() => {
      _winRecovery.frozenTimer = null;
      if (!win || win.isDestroyed() || app.isQuiting) return;
      logBackend("[window] page unresponsive for 60 s - restarting the page process");
      try { wc.forcefullyCrashRenderer(); } catch (_) { reloadPage("page frozen"); }
    }, 60 * 1000);
  });
  wc.on("responsive", () => {
    if (_winRecovery.frozenTimer) {
      clearTimeout(_winRecovery.frozenTimer);
      _winRecovery.frozenTimer = null;
      logBackend("[window] page responsive again");
    }
  });

  if (_winRecovery.hooked) return;
  _winRecovery.hooked = true;

  const repaint = (why) => {
    try {
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.invalidate();
        logBackend(`[window] repaint (${why})`);
      }
    } catch (_) {}
  };

  app.on("child-process-gone", (_event, details) => {
    const type = String((details && details.type) || "");
    const reason = String((details && details.reason) || "unknown");
    logBackend(`[window] ${type || "child"} process gone: reason=${reason} exitCode=${details && details.exitCode}`);
    if (type !== "GPU" || app.isQuiting) return;
    _winRecovery.gpuGone.push(Date.now());
    if (_countRecent(_winRecovery.gpuGone, 10 * 60 * 1000) >= 2) {
      try {
        fs.writeFileSync(GPU_UNSAFE_MARKER, new Date().toISOString());
        logBackend("[window] graphics process lost twice in 10 min - the next launch uses software rendering");
      } catch (_) {}
    }
    setTimeout(() => repaint("graphics process restarted"), 1500);
  });

  try {
    const { powerMonitor, screen } = electron;
    powerMonitor.on("resume", () => setTimeout(() => repaint("resume"), 1500));
    powerMonitor.on("unlock-screen", () => setTimeout(() => repaint("unlock"), 1500));
    screen.on("display-metrics-changed", () => setTimeout(() => repaint("display changed"), 500));
    screen.on("display-added", () => setTimeout(() => repaint("display added"), 500));
  } catch (err) {
    logBackend(`[window] could not watch power/display events: ${err && err.message || err}`);
  }

  _winRecovery.metricsTimer = setInterval(() => {
    try {
      if (!mainWindow || mainWindow.isDestroyed()) return;
      const pagePid = mainWindow.webContents.getOSProcessId();
      const parts = [];
      for (const m of app.getAppMetrics()) {
        const label = m.pid === pagePid ? "page" : (m.type === "GPU" ? "gpu" : (m.type === "Browser" ? "shell" : null));
        if (!label) continue;
        const mb = Math.round(((m.memory && m.memory.workingSetSize) || 0) / 1024);
        const cpu = m.cpu ? Math.round(m.cpu.percentCPUUsage * 10) / 10 : 0;
        parts.push(`${label}=${mb}MB/${cpu}%`);
      }
      logBackend(`[window] metrics ${parts.join(" ")}`);
    } catch (_) {}
  }, 10 * 60 * 1000);
}

function createWindow() {
  const windowIconPath = app.isPackaged
    ? path.join(process.resourcesPath, "trustnode_logo.ico")
    : path.resolve(__dirname, "assets", "trustnode_logo.ico");

  mainWindow = new BrowserWindow({
    title: APP_WINDOW_TITLE,
    width: 1280,
    height: 860,
    minWidth: 1024,
    minHeight: 680,
    frame: false,
    transparent: false,
    backgroundColor: "#101216",
    titleBarStyle: "hidden",
    titleBarOverlay: false,
    icon: windowIconPath,
    autoHideMenuBar: false,
    show: false,
    webPreferences: {
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: false,
      // `plugins: true` enables Chromium's built-in PDF viewer so report
      // previews (<iframe src="blob:..."> with application/pdf) render inline.
      // Without this flag Electron shows the raw JSON / 401 body instead.
      plugins: true,
      preload: path.join(__dirname, "preload.js")
    }
  });

  mainWindow.setMenuBarVisibility(true);

  const backendUrl = `http://${currentBackendHost}:${currentBackendPort}`;
  const uiConfig = getUiSourceConfig();
  const envUiUrl = process.env.TRUSTNODE_UI_URL || "";
  const remoteUiUrl = envUiUrl || (uiConfig.mode === "remote" ? uiConfig.remoteUrl : "");
  const externalUiPath = uiConfig.mode === "external" ? String(uiConfig.localPath || "").trim() : "";
  const localUiIndex = app.isPackaged
    ? path.join(process.resourcesPath, "frontend", "dist", "index.html")
    : path.join(__dirname, "..", "frontend", "dist", "index.html");
  const localDevUrl = `http://127.0.0.1:5173/?backendUrl=${encodeURIComponent(backendUrl)}`;
  const loadExternalUi = () => {
    if (!externalUiPath) return false;
    const externalIndex = path.join(externalUiPath, "index.html");
    if (fs.existsSync(externalIndex)) {
      logBackend(`Loading external UI from ${externalIndex}`);
      mainWindow.loadFile(externalIndex, { query: { backendUrl } });
      return true;
    }
    logBackend(`External UI not found: ${externalIndex}`);
    return false;
  };
  const loadLocalUi = () => {
    if (app.isPackaged) {
      if (fs.existsSync(localUiIndex)) {
        mainWindow.loadFile(localUiIndex, { query: { backendUrl } });
      } else {
        mainWindow.loadURL(
          "data:text/html;charset=utf-8," +
            encodeURIComponent(
              `<html><body style="font-family:Segoe UI;padding:24px"><h2>Frontend bundle not found</h2><p>Expected: ${localUiIndex}</p></body></html>`
            )
        );
      }
    } else {
      mainWindow.loadURL(localDevUrl);
    }
  };

  if (remoteUiUrl) {
    const target = withBackendParam(remoteUiUrl, backendUrl);
    mainWindow.loadURL(target);
    mainWindow.webContents.once("did-fail-load", () => {
      logBackend(`Remote UI failed to load (${target}), falling back to local UI.`);
      if (!loadExternalUi()) loadLocalUi();
    });
  } else if (uiConfig.mode === "external") {
    if (!loadExternalUi()) loadLocalUi();
  } else {
    loadLocalUi();
  }

  attachWindowRecovery(mainWindow);

  mainWindow.once("ready-to-show", () => {
    mainWindowShown = true;
    applyOverlayTheme(currentOverlayTheme);
    mainWindow.show();
    mainWindow.focus();
    // Splash served its purpose — close it the moment the real UI is
    // ready to paint. A small delay lets the OS finish swapping focus
    // so the user doesn't see a brief blank gap between the splash
    // disappearing and the main window appearing.
    setTimeout(() => closeSplash(), 150);
  });

  mainWindow.on("close", async (event) => {
    if (!app.isQuiting) {
      event.preventDefault();
      const result = await dialog.showMessageBox(mainWindow, {
        type: "question",
        buttons: ["Exit and stop all", "Minimize to tray"],
        defaultId: 1,
        cancelId: 1,
        noLink: true,
        title: APP_DISPLAY_NAME,
        message: `Close ${APP_DISPLAY_NAME}`,
        detail:
          "Choose 'Exit and stop all' to stop all gateways and backend processes. Choose 'Minimize to tray' to keep running."
      });
      if (result.response === 0) {
        await gracefulShutdownAndQuit();
      } else {
        mainWindow.hide();
      }
    }
  });

  ipcMain.removeAllListeners("window:minimize");
  ipcMain.removeAllListeners("window:maximize");
  ipcMain.removeAllListeners("window:close");
  ipcMain.removeAllListeners("window:is-maximized");
  ipcMain.removeAllListeners("window:sync-titlebar-theme");

  ipcMain.on("window:minimize", () => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    mainWindow.minimize();
  });
  ipcMain.on("window:maximize", () => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    if (mainWindow.isMaximized()) {
      mainWindow.unmaximize();
    } else {
      mainWindow.maximize();
    }
  });
  ipcMain.on("window:close", () => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    mainWindow.close();
  });
  ipcMain.handle("window:is-maximized", () => {
    if (!mainWindow || mainWindow.isDestroyed()) return false;
    return mainWindow.isMaximized();
  });
  ipcMain.handle("window:sync-titlebar-theme", (_, payload = {}) => {
    const mode = String(payload?.mode || currentOverlayTheme || "dark").toLowerCase() === "light" ? "light" : "dark";
    return applyOverlayTheme(resolveOverlayPalette(mode));
  });
  // Operator 2026-06-18: renderer pushes auth state changes here. The
  // tray no longer TRUSTS the role field directly — it stores the JWT
  // and re-verifies via /api/auth/me on every right-click (Phase 3a).
  // This closes the spoof path where a compromised renderer could just
  // send {role:"admin"} to unlock LAN sharing.
  ipcMain.on("auth:role", async (_e, payload = {}) => {
    try {
      currentAuthToken = String(payload?.token || "");
      currentUsername  = String(payload?.username || "");
      // Best-effort initial verify — the right-click handler does the
      // authoritative check before showing the menu.
      await refreshAuthRole();
      try { rebuildTrayMenu(); } catch (_) {}
    } catch (_) {}
  });

  // Operator 2026-06-18: workspace inspection + reset for the
  // Settings page. The renderer NEVER touches disk directly; everything
  // routes through these IPCs so the file operations always run with
  // the tray's privileges (matters for ProgramData).
  ipcMain.removeHandler("workspace:detect");
  ipcMain.handle("workspace:detect", async () => {
    try {
      return { ok: true, workspaces: workspaceDetector.detectWorkspaces() };
    } catch (err) {
      return { ok: false, error: String(err && err.message || err) };
    }
  });
  ipcMain.removeHandler("workspace:current");
  ipcMain.handle("workspace:current", async () => {
    return { ok: true, dataDir: chosenWorkspaceDataDir || "" };
  });
  ipcMain.removeHandler("workspace:reset");
  ipcMain.handle("workspace:reset", async (_event, payload = {}) => {
    // Caller must echo the literal string "DELETE" so a renderer XSS or
    // an errant click can't wipe a workspace silently. Real confirmation
    // UI lives in the Settings page.
    if (String(payload?.confirm || "") !== "DELETE") {
      return { ok: false, error: "confirmation token missing" };
    }
    try {
      const userDataDir = app.getPath("userData");
      const result = workspaceDetector.resetCurrentWorkspace(userDataDir);
      // Force the tray to relaunch so the user picks a workspace fresh.
      if (result.ok) {
        setTimeout(() => {
          try { app.relaunch(); } catch (_) {}
          try { app.exit(0); } catch (_) {}
        }, 250);
      }
      return result;
    } catch (err) {
      return { ok: false, error: String(err && err.message || err) };
    }
  });

  ipcMain.removeHandler("dialog:pick-folder");
  ipcMain.handle("dialog:pick-folder", async (_event, options = {}) => {
    if (!mainWindow || mainWindow.isDestroyed()) return null;
    try {
      const defaultPath = String(options?.defaultPath || "").trim() || undefined;
      const result = await dialog.showOpenDialog(mainWindow, {
        title: String(options?.title || "Choose a folder"),
        properties: ["openDirectory", "createDirectory"],
        defaultPath,
        buttonLabel: String(options?.buttonLabel || "Select folder")
      });
      if (result.canceled) return null;
      const picked = Array.isArray(result.filePaths) ? result.filePaths[0] : null;
      return picked ? String(picked) : null;
    } catch (err) {
      logBackend(`Folder picker failed: ${String(err)}`);
      return null;
    }
  });
}

function monitorBackendStartup() {
  if (!app.isPackaged) return;
  // On slower or security-constrained machines the backend can take longer
  // to stabilize (or restart once) after process spawn. Keep polling first,
  // and only show an error page if it stays unhealthy for an extended period.
  const startedAt = Date.now();
  // First-launch onedir extraction + AV scanning on a fresh Windows machine
  // can take well over a minute. 90s gives the backend room to stabilize
  // before we paint a failure page.
  const maxWaitMs = 90000;
  const pollMs = 2000;
  const timer = setInterval(() => {
    if (!mainWindow || !mainWindow.webContents || mainWindow.isDestroyed()) {
      clearInterval(timer);
      return;
    }
    checkBackendHealth(currentBackendHost, currentBackendPort, 2000).then((alive) => {
      if (alive) {
        clearInterval(timer);
        return;
      }
      const elapsed = Date.now() - startedAt;
      if (elapsed < maxWaitMs) return;
      clearInterval(timer);
      if (!backendExited) {
        logBackend("Backend not healthy after extended startup grace period.");
      }
      const logPath = path.join(app.getPath("userData"), "backend.log");
      const details = backendLogs.slice(-30).join("\n");
      // Keep full diagnostics only in local log file; never expose traceback to end users.
      logBackend(
        `Backend unavailable after startup grace period (host=${currentBackendHost}:${currentBackendPort}, exitCode=${backendExitCode ?? "n/a"}). Recent logs:\n${details}`
      );
      const tailLines = backendLogs.slice(-15).join("\n");
      const safeTail = tailLines
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;");
      const failurePage = `<html><body style="font-family:Segoe UI;padding:24px;color:#111827;background:#fff">
            <h2>TrustNode service did not start</h2>
            <p>The local backend at <code>http://${currentBackendHost}:${currentBackendPort}</code> is not responding.</p>
            <p><strong>Common causes on a fresh machine:</strong></p>
            <ul>
              <li>Windows SmartScreen or antivirus blocked <code>trustnode-service.exe</code>. Allow it and relaunch.</li>
              <li>First-launch extraction is slow — wait 30s and reopen the app.</li>
              <li>Another process is holding port ${currentBackendPort}.</li>
            </ul>
            <p>Full log: <code>${path.join(app.getPath("userData"), "backend.log").replace(/\\/g, "\\\\")}</code></p>
            <details><summary>Recent backend output</summary>
              <pre style="background:#f3f4f6;padding:12px;border-radius:6px;white-space:pre-wrap;font-size:12px">${safeTail || "(no output captured)"}</pre>
            </details>
          </body></html>`;
      mainWindow.loadURL(
        "data:text/html;charset=utf-8," + encodeURIComponent(failurePage)
      );
    });
  }, pollMs);
}

function startBackendSupervisor() {
  if (backendMonitorTimer) return;
  backendMonitorTimer = setInterval(async () => {
    const alive = await checkBackendHealth(currentBackendHost, currentBackendPort);
    if (alive) return;
    if (backendStartsForbidden()) return;
    if (!backendProc && !backendStartPromise) {
      logBackend("Backend health check failed; attempting restart.");
      startBackend();
    }
  }, 10000);
}

function stopBackendSupervisor() {
  if (!backendMonitorTimer) return;
  clearInterval(backendMonitorTimer);
  backendMonitorTimer = null;
}

async function gracefulShutdownAndQuit() {
  app.isQuiting = true;
  try {
    await postStopAllGateways();
  } catch (_) {}
  stopBackendSupervisor();
  stopBackend();
  killBackendImageNamesWindows();
  app.quit();
  // Safety fallback: force process exit if quit hooks are blocked.
  setTimeout(() => {
    try {
      app.exit(0);
    } catch (_) {}
  }, 1000);
}

// Operator 2026-06-18: tray remembers the renderer's auth state so the
// LAN Sharing submenu can be gated to admin/super only. The React app
// pushes updates via ipcMain "auth:role" on login/logout. Defaults to
// "" so the menu shows "(admin login required)" until the operator
// signs into the app.
let currentUserRole = "";
let currentUsername = "";
let currentAuthToken = "";
let lastAuthVerifyAt = 0;

// Phase 3a (operator 2026-06-18): server-verify the renderer-supplied
// JWT via /api/auth/me. Resets currentUserRole and currentUsername to
// whatever the BACKEND says — not what the renderer claims. Cheap
// enough to call on every right-click; the backend resolves the JWT
// against its own cp_users table.
async function refreshAuthRole() {
  if (!currentAuthToken) {
    currentUserRole = "";
    currentUsername = "";
    return;
  }
  try {
    const port = currentBackendPort || BACKEND_PORT || 8000;
    const url = `http://127.0.0.1:${port}/api/auth/me`;
    const fetchFn = global.fetch || (await import("node-fetch")).default;
    const res = await fetchFn(url, {
      method: "GET",
      headers: { Authorization: `Bearer ${currentAuthToken}` },
      timeout: 1500,
    });
    if (!res.ok) {
      // Invalid / expired token — clear cached state.
      currentUserRole = "";
      currentUsername = "";
      return;
    }
    const body = await res.json();
    const u = body?.user || body || {};
    currentUserRole = String(u?.role || "").toLowerCase();
    currentUsername = String(u?.username || "");
    lastAuthVerifyAt = Date.now();
  } catch (_) {
    // Network blip / backend just restarted. Don't blank the cached
    // role — better to keep the previous truthy state for ~5s than
    // flicker the menu disabled mid-right-click.
    if (Date.now() - lastAuthVerifyAt > 5000) {
      currentUserRole = "";
      currentUsername = "";
    }
  }
}

// Operator 2026-06-17 (M11): cached LAN sharing state so the tray
// menu can render the right submenu labels + the right URLs without
// re-fetching on every right-click.
let lanSharingState = {
  enabled: false,
  running: false,
  bind_host: "127.0.0.1",
  ips: [],
  lite_urls: [],
  port: 8000,
  primary_port: 8000,
  lan_port: 0,
  candidates_tried: [],
  note: "",
  last_error: "",
  restart_required: false,
};

async function refreshLanSharingState() {
  try {
    const fetch = global.fetch || (await import("node-fetch")).default;
    const res = await fetch(`http://127.0.0.1:${currentBackendPort || BACKEND_PORT || 8000}/api/lan-sharing/status`, { method: "GET" });
    if (res.ok) {
      const body = await res.json();
      // Merge — don't replace. Replacing dropped `candidates_tried`,
      // `last_error`, etc. when the status route omitted them, which
      // is why the error dialog said "Candidates tried: (none)".
      lanSharingState = Object.assign({}, lanSharingState, body || {});
    }
  } catch (err) {
    lanSharingState.last_error = `status fetch failed: ${err && err.message || err}`;
  }
}

async function postLanSharing(action) {
  const url = `http://127.0.0.1:${currentBackendPort || BACKEND_PORT || 8000}/api/lan-sharing/${action}`;
  try {
    const fetch = global.fetch || (await import("node-fetch")).default;
    const res = await fetch(url, { method: "POST" });
    const text = await res.text();
    let body = {};
    try { body = JSON.parse(text); } catch (_) { body = { _raw: text }; }
    if (!res.ok) {
      lanSharingState = Object.assign({}, lanSharingState, body || {}, {
        last_error: `HTTP ${res.status}: ${(body && (body.detail || body.note)) || text.slice(0, 200)}`,
      });
      return null;
    }
    lanSharingState = Object.assign({}, lanSharingState, body || {});
    // After enable, fetch fresh status so candidates_tried + last_error
    // reflect the server's current view (the POST body returns the
    // start() result, but status returns the LAN socket's authoritative
    // state including any post-start failure).
    if (action === "enable") {
      await refreshLanSharingState();
    }
    return body || {};
  } catch (err) {
    lanSharingState.last_error = `request failed: ${err && err.message || err} (${url})`;
    return null;
  }
}

function createTray() {
  if (tray) return;  // created early at boot; later calls are no-ops
  const iconPath = app.isPackaged
    ? path.join(process.resourcesPath, "trustnode_logo.ico")
    : path.resolve(__dirname, "../../trustnode_logo.png");
  const icon = nativeImage.createFromPath(iconPath);
  tray = new Tray(icon.isEmpty() ? nativeImage.createEmpty() : icon);
  tray.setToolTip(APP_DISPLAY_NAME);
  rebuildTrayMenu();
  tray.on("double-click", () => {
    // Same recovery as second-instance: the tray icon is the other thing an
    // operator reaches for when the window has vanished, so it must be able to
    // bring one back rather than silently doing nothing.
    if (!mainWindow || mainWindow.isDestroyed()) {
      try {
        createWindow();
      } catch (err) {
        bootLog(`tray window recreate failed: ${err && err.message || err}`);
      }
      return;
    }
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.show();
    mainWindow.focus();
  });
  // Refresh sharing state when the menu is about to be shown so URLs /
  // IPs stay current.
  tray.on("right-click", async () => {
    // Operator 2026-06-18 (Phase 3a): server-verify the auth role on
    // EVERY right-click instead of trusting whatever the renderer
    // pushed last. A compromised renderer can't spoof admin past
    // this gate because we re-read from the backend each time.
    await Promise.all([refreshLanSharingState(), refreshAuthRole()]);
    rebuildTrayMenu();
    if (process.platform === "win32" && tray.popUpContextMenu) {
      try { tray.popUpContextMenu(); } catch (_) {}
    }
  });
  // First-time fetch so the menu is already populated.
  setTimeout(() => { refreshLanSharingState().then(rebuildTrayMenu); }, 2000);
}

function rebuildTrayMenu() {
  if (!tray) return;
  // Build per-URL submenus so the operator can click to copy + open.
  // Operator 2026-08-21 (Remote Access): one entry per surface — Edge (full
  // runtime), Local View (read-only React client view) and the legacy Lite —
  // over HTTP and, when available, HTTPS.
  const urlItem = (u) => ({
    label: u,
    click: () => {
      try {
        const { clipboard, shell } = require("electron");
        clipboard.writeText(u);
        shell.openExternal(u).catch(() => {});
      } catch (_) {}
    }
  });
  const httpsUrls = (lanSharingState.https && lanSharingState.https.urls) || {};
  // 2026-10-17, asked: "what would be the other options than give users IPs
  // for the lan sharing? can we create a url more user friendly?" - the
  // backend has computed hostname URLs all along (lan_sharing /status returns
  // hostname_urls for http AND https); the tray simply never showed them, so
  // everyone was handed a raw 192.168.x.x to type on a phone keyboard.
  //
  // The machine name goes FIRST because it is the one a person can type and
  // it survives a DHCP lease change. The IPs stay underneath as the fallback
  // for a network where name resolution does not work.
  const hostUrls = lanSharingState.hostname_urls || {};
  const hostUrlsHttps =
    (lanSharingState.https && lanSharingState.https.hostname_urls) || {};
  const surfaceItems = (label, httpList, httpsList, hostHttp, hostHttps) => {
    const items = [{ label, enabled: false }];
    const seen = new Set();
    const push = (u) => {
      if (!u || seen.has(u)) return;
      seen.add(u);
      items.push(urlItem(u));
    };
    (hostHttps || []).forEach(push);
    (hostHttp || []).forEach(push);
    (httpsList || []).forEach(push);
    (httpList || []).forEach(push);
    if (items.length === 1) items.push({ label: "  (no LAN address detected)", enabled: false });
    return items;
  };
  const liteSubmenu = [
    ...surfaceItems("TrustNode Edge (full runtime):", lanSharingState.full_urls,
                    httpsUrls.full, hostUrls.full, hostUrlsHttps.full),
    { type: "separator" },
    ...surfaceItems("TrustNode Local View (read-only):", lanSharingState.view_urls,
                    httpsUrls.view, hostUrls.view, hostUrlsHttps.view),
    { type: "separator" },
    // 2026-10-17: "lite (legacy ...) should be called Web Lite".
    ...surfaceItems("Web Lite:", lanSharingState.lite_urls,
                    httpsUrls.lite, hostUrls.lite, hostUrlsHttps.lite),
  ];
  const lanSubmenu = [
    {
      label: lanSharingState.running
        ? `Remote Access: ON (http ${lanSharingState.lan_port || lanSharingState.port || 8000}${lanSharingState.https_port ? ` · https ${lanSharingState.https_port}` : ""})`
        : (lanSharingState.enabled ? "Remote Access: bind failed" : "Remote Access: OFF"),
      enabled: false,
    },
    { type: "separator" },
    {
      label: "Turn ON",
      enabled: !lanSharingState.running,
      click: async () => {
        await postLanSharing("enable");
        // Give the backend ~300 ms to bind the second socket and
        // surface the new IPs in /status before we re-render the menu.
        await new Promise((r) => setTimeout(r, 300));
        await refreshLanSharingState();
        rebuildTrayMenu();
        if (!lanSharingState.running) {
          const { dialog: dlg } = require("electron");
          const tried = (lanSharingState.candidates_tried || []).join(", ");
          const err = lanSharingState.last_error || lanSharingState.note || "unknown error";
          dlg.showMessageBox({
            type: "warning",
            title: "LAN sharing failed to start",
            message: "LAN sharing could not bind to any candidate port.",
            detail:
              `Candidates tried: ${tried || "(none)"}\n\n` +
              `Backend reported: ${err}\n\n` +
              "Most common causes:\n" +
              "  • Another process is already listening on those ports — close it and try again.\n" +
              "  • Windows Firewall blocked the bind: allow this app on Private + Public networks.\n" +
              "  • Antivirus / endpoint protection is in the way.",
          });
        } else {
          // Print the actual URLs the operator should share.
          const port = lanSharingState.lan_port || lanSharingState.port;
          console.log(`LAN sharing live on port ${port}, URLs:`, lanSharingState.lite_urls);
        }
      }
    },
    {
      label: "Turn OFF",
      enabled: lanSharingState.running,
      click: async () => {
        await postLanSharing("disable");
        await new Promise((r) => setTimeout(r, 200));
        await refreshLanSharingState();
        rebuildTrayMenu();
      }
    },
    { type: "separator" },
    {
      label: "URLs (click to copy + open):",
      enabled: false,
    },
    ...liteSubmenu,
  ];

  const menu = Menu.buildFromTemplate([
    {
      label: "Open",
      click: () => { if (mainWindow) mainWindow.show(); }
    },
    {
      // Open the FULL React app in the user's default browser. The backend
      // already serves it over HTTP at /trustnode/full/app/ (the same path used
      // for LAN sharing), so a browser can render it — unlike the packaged
      // Electron window which loads the UI from a file:// bundle.
      label: "Open in browser",
      click: () => {
        try {
          const { shell } = require("electron");
          const host = currentBackendHost && currentBackendHost !== "0.0.0.0" ? currentBackendHost : "127.0.0.1";
          const url = `http://${host}:${currentBackendPort || BACKEND_PORT || 8000}/trustnode/full/app/`;
          shell.openExternal(url).catch(() => {});
        } catch (_) {}
      }
    },
    {
      label: "Hide",
      click: () => { if (mainWindow) mainWindow.hide(); }
    },
    { type: "separator" },
    // Operator 2026-06-18: LAN Sharing is admin-only. When no admin has
    // signed into the app yet, the item is shown but disabled with a
    // hint so the operator knows what to do.
    (() => {
      const isAdmin = currentUserRole === "admin" || currentUserRole === "super";
      if (isAdmin) {
        return { label: `LAN Sharing  (${currentUsername || "admin"})`, submenu: lanSubmenu };
      }
      return {
        label: currentUsername
          ? `LAN Sharing — admin only (signed in as ${currentUsername})`
          : "LAN Sharing — sign in as admin",
        enabled: false,
      };
    })(),
    {
      label: "Restart Backend",
      click: async () => {
        const { stopped, pid } = await stopBackendAndWait();
        if (!stopped) {
          try {
            dialog.showMessageBox({
              type: "warning",
              title: "TrustNode service did not stop",
              message: `The TrustNode service (process ${pid}) did not stop, so a new one was not started.`,
              detail: "Starting a second service while the first one still holds the database makes both hang. "
                + "Wait a minute and try again, or end trustnode-service.exe in Task Manager.",
            });
          } catch (_) {}
          return;
        }
        startBackend();
      }
    },
    { type: "separator" },
    {
      label: "Exit",
      click: async () => { await gracefulShutdownAndQuit(); }
    }
  ]);
  tray.setContextMenu(menu);
  // Update tooltip with the LAN status for at-a-glance state.
  const tip = lanSharingState.enabled
    ? `${APP_DISPLAY_NAME} | LAN sharing ON (${(lanSharingState.ips || []).join(", ") || "no IPs"})`
    : `${APP_DISPLAY_NAME} | LAN sharing OFF`;
  try { tray.setToolTip(tip); } catch (_) {}
}

async function bootSequence() {
  app.setName(APP_DISPLAY_NAME);
  if (process.platform === "win32") {
    // Keep the AppUserModelId aligned with electron-builder's appId so the
    // shortcut and the running process share an identity (otherwise Windows
    // shows the tray icon as a separate "Electron" app in the start menu).
    app.setAppUserModelId("com.trustnode.edge");
    // Avoid killing backend images on startup by default.
    // On some machines this creates startup races where UI loads before a stable API.
    const killOnStart = String(process.env.TRUSTNODE_KILL_STALE_BACKEND_ON_START || "0").toLowerCase();
    if (["1", "true", "yes", "on"].includes(killOnStart)) {
      killBackendImageNamesWindows();
    }
  }
  Menu.setApplicationMenu(null);

  // Operator 2026-06-18: workspace detection runs BEFORE the splash so
  // the user makes the keep-existing-or-fresh choice on a clean dialog
  // (not over a splash). The dialog only shows on installs that find
  // existing data AND haven't been answered yet; subsequent launches go
  // straight through.
  try {
    const userDataDir = app.getPath("userData");
    const choice = await workspaceDetector.detectAndChooseWorkspace({
      userDataDir,
      electron,
    });
    if (choice === null) {
      // User picked "Cancel" — quit gracefully without spawning backend.
      bootLog("workspace detector: user cancelled at first-launch dialog");
      app.quit();
      return;
    }
    chosenWorkspaceDataDir = String(choice.dataDir || "");
    bootLog(
      `workspace detector: dataDir=${chosenWorkspaceDataDir} ` +
      `reason=${choice.reason} ` +
      `fresh=${choice.fresh} ` +
      `backup=${choice.backupPath || "(none)"} ` +
      `detected=${(choice.detectedPaths || []).length}`,
    );
  } catch (err) {
    // Detector must never block boot. On unexpected failure, fall back
    // to the legacy auto-detect path inside resolveBackendDataDir().
    bootLog(`workspace detector failed (continuing with legacy auto-detect): ${String(err && err.message || err)}`);
  }

  // Show the splash IMMEDIATELY so the user gets feedback the moment
  // the EXE is launched. startBackend() can take 5–20 s on a fresh
  // SmartScreen-scanning machine; without a splash the user sees a
  // blank desktop and reasonably assumes nothing is happening.
  // The breadcrumb is set immediately before the first window in the process
  // is created and cleared once it exists; see FIRST_WINDOW_PENDING above.
  markFirstWindowPending();
  try {
    createSplashWindow();
  } catch (err) {
    // The splash is feedback, not a dependency. createSplashWindow() was the
    // only unguarded statement between the workspace detector and the backend
    // spawn - the tray call right below it has always been wrapped - so a
    // throw here used to skip startBackend() entirely and present as "the
    // backend is not responding".
    bootLog(`splash creation threw (continuing without it): ${err && err.stack || err}`);
  }
  // Operator 2026-08-21 (NO-ORPHANS): tray icon EARLY so "Quit TrustNode" is
  // always one click away — even if the main window never appears — and the
  // headless watchdog from here on guarantees something is always visible.
  try { createTray(); } catch (err) { bootLog(`early tray failed: ${err && err.message || err}`); }
  startHeadlessWatchdog();
  updateSplashStatus("Starting service…");
  await ensureNoStaleBackend();
  if (bootPhase === "aborted") return;
  await startBackend();
  updateSplashStatus("Service started. Waiting for health…");
  // The supervisor starts once boot is over: during boot this sequence owns
  // restarts, and two owners started two backends (2026-12-05).

  // Operator 2026-06-25 (simplification): the splash has ONE job —
  // wait until the backend is alive (i.e. /api/health returns 200).
  // No contract gates, no boot_error.json, no route-registry
  // assertions. If the backend is dead the user gets a single
  // honest failure message + Retry + Skip. That's it.
  let splashResolver = null;
  ipcMain.on("splash:retry", () => { if (splashResolver) { const r = splashResolver; splashResolver = null; r("retry"); } });
  ipcMain.on("splash:skip",  () => { if (splashResolver) { const r = splashResolver; splashResolver = null; r("skip"); } });

  // Operator 2026-08-21 (BOOT-HEALTH FIX): the old wait gave the backend a
  // flat 30 s with 500 ms probes and no notion of whether the process was
  // even alive. On large installs boot-time lock contention made every probe
  // time out although uvicorn was up at +5 s, so users saw "did not respond"
  // on EVERY launch (backend.log 2026-08-21: uvicorn up +5 s, first deferred
  // step +59 s). The backend side is fixed too (/api/health is now lock-free);
  // this side: 1500 ms probes, a 120 s budget (TRUSTNODE_BOOT_HEALTH_BUDGET_MS),
  // live elapsed status on the splash, a dead process fails FAST instead of
  // waiting out the budget, and the outcome is logged with timings so the
  // release gate (scripts/boot_log_check.py) can assert spawn->200 <= 15 s.
  const BOOT_HEALTH_BUDGET_MS = Math.max(
    30000,
    Number(process.env.TRUSTNODE_BOOT_HEALTH_BUDGET_MS || 120000) || 120000
  );
  const waitForHealth = async (deadlineMs, label = "boot") => {
    const startedAt = Date.now();
    let lastStatusAt = 0;
    while (Date.now() < deadlineMs) {
      if (ownsBackendProcess && backendExited) {
        logBackend(`Backend health wait aborted: process exited (code ${backendExitCode ?? "null"}) after ${Date.now() - startedAt} ms [${label}]`);
        return false;
      }
      try {
        if (await checkBackendHealth(currentBackendHost, currentBackendPort, 1500)) {
          const sinceSpawn = backendSpawnAtMs ? (Date.now() - backendSpawnAtMs) : null;
          logBackend(
            `Backend health OK after ${Date.now() - startedAt} ms of polling` +
            (sinceSpawn !== null ? ` (${sinceSpawn} ms since spawn)` : "") +
            ` [${label}]`
          );
          return true;
        }
      } catch (_) { /* keep polling */ }
      const now = Date.now();
      if (now - lastStatusAt >= 2000) {
        lastStatusAt = now;
        updateSplashStatus(`${describeBootState()}… ${formatElapsed(now - (backendSpawnAtMs || startedAt))}`);
      }
      await new Promise((r) => setTimeout(r, 250));
    }
    logBackend(
      `Backend health wait TIMED OUT after ${Date.now() - startedAt} ms (budget ${deadlineMs - startedAt} ms); ` +
      `processExited=${backendExited} exitCode=${backendExitCode ?? "null"} owns=${ownsBackendProcess} [${label}]`
    );
    return false;
  };

  const showSplashChoice = (lines, primaryLabel, secondaryLabel, tone) => {
    try {
      splashWindow && splashWindow.webContents && splashWindow.webContents.send("splash:failures", {
        failures: lines, primaryLabel, secondaryLabel, tone,
      });
    } catch (_) {}
  };
  const waitForSplashChoice = () => new Promise((res) => { splashResolver = res; });

  // 2026-12-06, customer edge: a backend that is still RUNNING is starting, not
  // failing. On a 72 GB store the database open took 2.5 to 9 minutes; at 120 s
  // the splash said "did not respond ... may have failed to start" and offered
  // Retry, which killed the backend mid-open so the next one had to start over.
  // Now: running -> say what it is doing and offer to keep waiting or open the
  // app; only a process that has actually ENDED is reported as a failure.
  let backendAlive = await waitForHealth(Date.now() + BOOT_HEALTH_BUDGET_MS);
  while (!backendAlive) {
    if (bootPhase === "aborted") return;
    const processRunning = Boolean(backendProc) && ownsBackendProcess && !backendExited;
    if (processRunning) {
      const phase = describeBootState();
      const took = formatElapsed(Date.now() - (backendSpawnAtMs || Date.now()));
      logBackend(`Backend still starting after ${took} (${backendBootState || "no state line yet"}); asking the operator`);
      updateSplashStatus(`${phase}… ${took}`);
      showSplashChoice([
        `TrustNode is still starting: ${phase.toLowerCase()} (${took}).`,
        "This can take a few minutes, especially after the computer was switched off without "
          + "closing TrustNode. Nothing is wrong and no data is lost.",
      ], "Keep waiting", "Open the app now", "info");
      // Keep watching while the question is on screen: an operator who has
      // walked away must not come back to a prompt in front of a backend that
      // has been ready for minutes.
      const watch = { cancelled: false };
      const watchStartedAt = Date.now();
      const healthOrExit = (async () => {
        while (!watch.cancelled) {
          if (ownsBackendProcess && backendExited) return "exited";
          if (await checkBackendHealth(currentBackendHost, currentBackendPort, 1500)) return "healthy";
          await new Promise((r) => setTimeout(r, 1000));
        }
        return null;
      })();
      const action = await Promise.race([waitForSplashChoice(), healthOrExit]);
      watch.cancelled = true;
      splashResolver = null;
      showSplashChoice([]);
      if (action === "healthy") {
        const sinceSpawn = backendSpawnAtMs ? (Date.now() - backendSpawnAtMs) : null;
        logBackend(
          `Backend health OK after ${Date.now() - watchStartedAt} ms of polling` +
          (sinceSpawn !== null ? ` (${sinceSpawn} ms since spawn)` : "") + " [wait]"
        );
        backendAlive = true;
        break;
      }
      if (action === "exited") continue;
      if (action === "skip") break;
      backendAlive = await waitForHealth(Date.now() + BOOT_HEALTH_BUDGET_MS, "wait");
      continue;
    }
    updateSplashStatus("The TrustNode service stopped");
    const reason = backendExited
      ? `The TrustNode service stopped (exit code ${backendExitCode ?? "unknown"}) before it was ready.`
      : "The TrustNode service is not running.";
    showSplashChoice([
      reason,
      `Details: ${path.join(app.getPath("userData"), "backend.log")}`,
    ], "Try again", "Open the app anyway", "error");
    const action = await waitForSplashChoice();
    if (action === "skip") break;
    showSplashChoice([]);
    updateSplashStatus("Restarting the TrustNode service…");
    await stopBackendAndWait();
    await new Promise((r) => setTimeout(r, 1000));
    try { await startBackend(); } catch (_) {}
    updateSplashStatus("Waiting for the service…");
    backendAlive = await waitForHealth(Date.now() + BOOT_HEALTH_BUDGET_MS, "retry");
  }
  if (bootPhase === "aborted") return;
  startBackendSupervisor();

  // Boot probe: check every configured device + DB reaches its
  // endpoint. ONE call to /api/boot-probe. Three outcomes only:
  //   - probe returned and probe.ok === true → proceed.
  //   - probe returned and probe.ok === false → show the failure
  //     list + Retry/Skip.
  //   - probe couldn't run (404, network, etc.) → proceed silently
  //     (don't trap the user behind an endpoint issue; the
  //     React-side card poller will surface device status).
  if (backendAlive) {
    updateSplashStatus("Checking device & database connections…");
    let probeDone = false;
    while (!probeDone) {
      const probe = await fetchBootProbe(currentBackendHost, currentBackendPort, 8000);
      if (!probe) {
        // Endpoint unreachable — proceed; UI will surface real status.
        probeDone = true;
        break;
      }
      if (probe.ok) {
        probeDone = true;
        break;
      }
      // probe.ok === false with a real failure list.
      const fails = Array.isArray(probe.failures) && probe.failures.length
        ? probe.failures.map(String)
        : ["One or more connections are not reachable."];
      try {
        splashWindow && splashWindow.webContents && splashWindow.webContents.send("splash:failures", { failures: fails });
      } catch (_) {}
      updateSplashStatus(`${fails.length} connection${fails.length === 1 ? "" : "s"} not reachable`);
      const action = await new Promise((res) => { splashResolver = res; });
      if (action === "skip") break;
      updateSplashStatus("Re-checking connections…");
    }
  }

  updateSplashStatus("Loading interface…");
  bootPhase = "ready";
  createWindow();
  monitorBackendStartup();
  createTray();
}

app.whenReady().then(() => bootSequence().catch((err) => {
  abortBoot(`boot sequence failed: ${err && err.stack || err}`, 1);
}));

app.on("second-instance", () => {
  // 2026-09-03, reported: "front end collapsed and not showing the windows of
  // the app anymore". This used to `return` when the window object was gone.
  // window-all-closed deliberately keeps the app alive, so a DESTROYED window
  // left a running app with no UI at all - and the second launch only said
  // "Trustnode is already running" and quit. There was no way back short of
  // killing the process. Recreate it instead: relaunching the app is the most
  // obvious thing an operator does when nothing is on screen, and it should
  // work.
  if (!mainWindow || mainWindow.isDestroyed()) {
    try {
      createWindow();
    } catch (err) {
      bootLog(`second-instance window recreate failed: ${err && err.message || err}`);
    }
    return;
  }
  if (mainWindow.isMinimized()) mainWindow.restore();
  mainWindow.show();
  mainWindow.focus();
});

app.on("before-quit", () => {
  app.isQuiting = true;
  quitting = true;  // Item 3: tells respawnBackendWithBackoff to give up.
  // Ensure no gateway loop keeps writing if backend survives app close.
  try {
    postStopAllGateways();
  } catch (_) {}
  stopBackendSupervisor();
  stopBackend();
  killBackendImageNamesWindows();
});

app.on("window-all-closed", (event) => {
  if (!app.isQuiting) {
    event.preventDefault();
    return;
  }
});
