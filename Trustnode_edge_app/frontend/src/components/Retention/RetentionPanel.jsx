/* Backup & Retention — storage status, retention policy, and backups.
   Operator 2026-08-21. Backed by services/retention_engine.py.

   Replaces three legacy cards (summary strip / Snapshot Backups / Retention and
   Cleanup Policy). The legacy retention card exposed four "keep days" numbers
   that mapped onto a job which, on a live edge, deleted raw history without ever
   aggregating it. This panel talks to the tiered engine instead and always shows
   the operator what a setting will actually cost in disk.

   Every mutating control is disabled unless `canEdit` AND the user is an admin;
   the server enforces the same rule and answers 403 otherwise. */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  getRetentionStatus, getRetentionOptions, listRetentionPolicies,
  saveRetentionPolicyV2, activateRetentionPolicy, deactivateRetentionPolicy,
  deleteRetentionPolicy, estimateRetentionPolicy, runRetentionV2, getRetentionRunsV2,
  compactDatabase, cancelDatabaseCompaction,
  listBackupsV2, createBackupV2, restoreBackupV2, cancelBackupRestore,
  getPurgeTargets, purgeData,
  deleteBackupV2, backupDownloadUrl, getStorageStatus,
} from "../../api";

/* ------------------------------------------------------------------ utils */
//: The things an operator may delete. Keys must match _PURGE_TARGETS in
//  routers/retention.py - the server rejects anything it does not know, so a
//  drift here shows up as a 400 rather than as a silent no-op.
const PURGE_TARGETS = [
  { key: "historian_raw", label: "Full-detail history" },
  { key: "historian_rollups", label: "Summarised history" },
  { key: "app_logs", label: "Application logs" },
  { key: "reports_metadata", label: "Report records" },
  { key: "telemetry_cycles", label: "Collection cycles" },
  { key: "telemetry_audit", label: "Collection audit" },
];

function describePurgeCloud(v) {
  if (v === undefined || v === null) return "—";
  if (typeof v === "number") return fmtCount(v);
  if (v.skipped) return v.skipped;
  if (v.error) return `error: ${String(v.error).slice(0, 60)}`;
  return fmtCount(v.rows);
}

function purgeRowCount(preview) {
  let n = 0;
  Object.values((preview || {}).results || {}).forEach((v) => {
    if (typeof v.local === "number") n += v.local;
    if (v.cloud && typeof v.cloud.rows === "number") n += v.cloud.rows;
  });
  return n;
}

function fmtBytes(n) {
  const v = Number(n || 0);
  if (!v) return "0 B";
  if (v >= 1e9) return `${(v / 1e9).toFixed(2)} GB`;
  if (v >= 1e6) return `${(v / 1e6).toFixed(1)} MB`;
  if (v >= 1e3) return `${(v / 1e3).toFixed(0)} kB`;
  return `${v} B`;
}
function fmtCount(n) {
  return Number(n || 0).toLocaleString();
}
function fmtTs(ts) {
  if (!ts) return "—";
  const s = String(ts).replace("T", " ");
  return s.length > 19 ? s.slice(0, 19) : s;
}
function fmtAge(seconds) {
  const s = Number(seconds || 0);
  if (!Number.isFinite(s)) return "—";
  if (s < 90) return `${Math.round(s)}s`;
  if (s < 5400) return `${Math.round(s / 60)}m`;
  if (s < 172800) return `${(s / 3600).toFixed(1)}h`;
  return `${(s / 86400).toFixed(1)}d`;
}

const DURATION_UNITS = [
  { label: "hours", s: 3600 },
  { label: "days", s: 86400 },
  { label: "weeks", s: 604800 },
  { label: "months", s: 2592000 },
  { label: "years", s: 31536000 },
];

/** "30d" -> {n: 30, unit: 86400} for the two-field editor. */
function splitDuration(text) {
  const m = String(text || "").trim().match(/^(\d+(?:\.\d+)?)(s|m|h|d|w|mo|y)$/i);
  if (!m) return { n: 30, unit: 86400 };
  const n = Number(m[1]);
  const unit = { s: 1, m: 60, h: 3600, d: 86400, w: 604800, mo: 2592000, y: 31536000 }[m[2].toLowerCase()];
  const known = DURATION_UNITS.find((u) => u.s === unit);
  if (known) return { n, unit };
  const secs = n * unit;
  for (let i = DURATION_UNITS.length - 1; i >= 0; i -= 1) {
    if (secs >= DURATION_UNITS[i].s && secs % DURATION_UNITS[i].s === 0) {
      return { n: secs / DURATION_UNITS[i].s, unit: DURATION_UNITS[i].s };
    }
  }
  return { n: Math.max(1, Math.round(secs / 3600)), unit: 3600 };
}
function joinDuration(n, unitSeconds) {
  const suffix = { 3600: "h", 86400: "d", 604800: "w", 2592000: "mo", 31536000: "y" }[unitSeconds] || "d";
  return `${Math.max(1, Math.round(Number(n) || 1))}${suffix}`;
}

/* 2026-12-07, reported: "did not save", "the delete option is only shown
   sometimes", "does not let me change the configuration of each group".
   Nothing on this page was broken on its own; it hid what happened:
     - a refused save was written into the Storage card, BEHIND the editor;
     - a status call that had not answered read as "no policy is active" and
       took "Turn off" and the levels with it until it did;
     - when the options call failed, every "one value every" list was empty;
     - a number field snapped back to 1 the moment it was cleared.
   The same list the server offers (RESOLUTION_CHOICES in retention_engine.py),
   for when the options call has not answered. */
const FALLBACK_RESOLUTIONS = [
  ["5s", 5], ["10s", 10], ["15s", 15], ["30s", 30],
  ["1m", 60], ["5m", 300], ["10m", 600], ["15m", 900], ["30m", 1800],
  ["1h", 3600], ["2h", 7200], ["4h", 14400], ["6h", 21600], ["12h", 43200],
  ["1d", 86400],
].map(([label, seconds]) => ({ label, seconds }));

//: Which card an action's result is shown in - beside the button pressed.
const NOTE_PLACE = {
  save: "policy", activate: "policy", deact: "policy", del: "policy",
  bkcfg: "backups", bkfull: "backups", restore: "backups", delbk: "backups",
  cancelrestore: "backups",
};

function PlacedNote({ note, place }) {
  if (!note || (note.place || "storage") !== place) return null;
  return (
    <div className={note.tone === "error" ? "error" : "info-note"} style={{ marginTop: 10 }}>
      {note.text}
    </div>
  );
}

/* A number the operator can retype. The field was bound to the saved value,
   which is never below 1 - so clearing it to type a new number snapped
   straight back to "1" and typing 14 gave 114. The typed text is kept here;
   a number of 1 or more is applied as it is typed, anything else goes back to
   the saved value on leaving the field. */
function KeepNumber({ value, onCommit }) {
  const [text, setText] = useState(String(value));
  useEffect(() => { setText(String(value)); }, [value]);
  return (
    <input type="number" min="1" style={{ width: 70 }} value={text}
      onChange={(e) => {
        const raw = e.target.value;
        setText(raw);
        const n = Number(raw);
        if (raw !== "" && Number.isFinite(n) && n >= 1) onCommit(Math.round(n));
      }}
      onBlur={() => setText(String(value))} />
  );
}

function blankPolicy() {
  return {
    id: "",
    name: "New retention policy",
    raw: { keep: "2d" },
    tiers: [
      { keep: "30d", resolution: "1m", aggregate: "avg" },
      { keep: "1y", resolution: "15m", aggregate: "avg" },
    ],
    text_tags: { keep: "1y" },
    maintenance: { window_local: "", catch_up_outside_window: true, max_run_minutes: 30, pace_ms_per_batch: 20, archive_before_prune: false, archive_location: "", auto_compact: true, auto_compact_free_pct: 25, auto_compact_min_free_gb: 2 },
    cloud: { enabled: false, keep: "365d" },
    other_data: {},
    backups: { enabled: true, config_daily_keep: 14, historian_weekly_keep: 0, location: "" },
  };
}

/** A policy in one sentence: what is kept in full, what replaces it, and for how
    long. The tier list is the part operators consistently read as jargon. */
function describePolicyPlain(policy) {
  const rawKeep = policy?.raw?.keep || "";
  const tiers = Array.isArray(policy?.tiers) ? policy.tiers : [];
  if (!rawKeep && !tiers.length) return "";
  const parts = [];
  if (rawKeep) parts.push(`every reading for ${rawKeep}`);
  tiers.forEach((t) => {
    if (!t?.keep) return;
    parts.push(`then one ${t.aggregate || "avg"} per ${t.resolution || "1m"} for ${t.keep}`);
  });
  return `Keeps ${parts.join(", ")}. Anything older is removed.`;
}

/* ------------------------------------------------------------------ panel */

/* What the databases actually weigh. Kept deliberately blunt: a size, how much
   of it is dead space, and whether anything is cleaning up on its own. */
// The CLOUD copy only.
//
// 2026-10-19, reported: "the database and retention page is not showing all
// the information correct ... no duplicated data ... has to be minimum
// information for the users to not get confused".
//
// This card used to repeat four things the Storage table below already
// shows - database size, reading count, dead space and whether a policy is
// active - from a SECOND endpoint. When that endpoint was slow or failed the
// page said "0 MB / 0 readings / no policy" directly above a table reading
// "13.49 GB / 17,306,633 readings / Lean - Active". Two sources for one fact
// is how a page contradicts itself.
//
// The edge's own numbers now come from one place (the Storage table). What
// is left here is the only thing that table does NOT know: the cloud
// database, which lives on another machine entirely. It renders nothing at
// all when no cloud database is configured.
function CloudSizeStrip({ status, onRefresh, busy }) {
  const cloud = status?.cloud || {};
  if (!status || cloud.configured === false) return null;
  const gb = (n) => {
    const v = Number(n || 0);
    if (!Number.isFinite(v) || v <= 0) return "0 MB";
    return v >= 1e9 ? `${(v / 1e9).toFixed(2)} GB` : `${Math.round(v / 1e6)} MB`;
  };
  return (
    <section className="card" style={{ marginBottom: 12 }}>
      <div className="row" style={{ justifyContent: "space-between", alignItems: "center" }}>
        <h4 className="wcfg-card-title" style={{ margin: 0 }}>Cloud database</h4>
        <button type="button" className="btn btn-sm" onClick={onRefresh} disabled={busy}>
          {busy ? "Checking…" : "Refresh"}
        </button>
      </div>
      <div style={{ marginTop: 6 }}>
        {cloud.error ? cloud.error : gb(cloud.database_bytes)}
        {cloud.error ? null : (
          <span className="dashboard-query-hint">
            {" · "}{Number(cloud.historian_rows || 0).toLocaleString()} readings
          </span>
        )}
      </div>
      {/* The historian is the usual culprit but not always: on 2026-08-31 the
          cloud database was still 20 GB with the historian emptied. */}
      {Array.isArray(cloud.tables) && cloud.tables.length ? (
        <div style={{ display: "flex", flexWrap: "wrap", gap: 8, marginTop: 6 }}>
          {cloud.tables.slice(0, 6).map((t) => (
            <span key={t.name} className="pill" title={t.name}>
              {t.name}: {gb(t.bytes)}
            </span>
          ))}
        </div>
      ) : null}
    </section>
  );
}

export default function RetentionPanel({ canEdit = false, isAdmin = false }) {
  const editable = Boolean(canEdit && isAdmin);

  const [status, setStatus] = useState(null);
  const [options, setOptions] = useState(null);
  const [policies, setPolicies] = useState([]);
  const [backups, setBackups] = useState([]);
  const [runs, setRuns] = useState([]);
  const [busy, setBusy] = useState("");
  const [note, setNote] = useState(null);           // {tone, text}
  const [editor, setEditor] = useState(null);       // policy draft or null
  const [estimate, setEstimate] = useState(null);
  const [estimateError, setEstimateError] = useState("");
  const [editorError, setEditorError] = useState("");   // shown INSIDE the editor
  const [statusError, setStatusError] = useState("");
  const [policiesLoaded, setPoliciesLoaded] = useState(false);
  const [policiesError, setPoliciesError] = useState("");
  const [optionsError, setOptionsError] = useState("");
  const estimateSeq = useRef(0);
  //: Local and cloud sizes. Loaded once on open and on demand - it is a
  //: COUNT over the historian plus a cloud round trip, so it does not
  //: belong on a poll.
  const [storage, setStorage] = useState(null);
  const [storageBusy, setStorageBusy] = useState(false);
  const [confirm, setConfirm] = useState(null);     // {title, message, onConfirm}
  const [purgeTargets, setPurgeTargets] = useState([]);
  const [purgeBefore, setPurgeBefore] = useState("");
  const [purgeScope, setPurgeScope] = useState("local");
  const [purgePreview, setPurgePreview] = useState(null);
  const [purgeError, setPurgeError] = useState("");
  const estimateTimer = useRef(null);
  const mounted = useRef(true);

  useEffect(() => () => { mounted.current = false; if (estimateTimer.current) clearTimeout(estimateTimer.current); }, []);

  const loadStorage = useCallback(async () => {
    setStorageBusy(true);
    try {
      const res = await getStorageStatus();
      if (mounted.current) setStorage(res || null);
    } catch (err) {
      // A size panel that cannot load must not take the page with it.
      if (mounted.current) setStorage({ error: String(err?.message || err) });
    } finally {
      if (mounted.current) setStorageBusy(false);
    }
  }, []);

  useEffect(() => { loadStorage(); }, [loadStorage]);

  const flash = useCallback((tone, text, place = "storage") => {
    if (!mounted.current) return;
    setNote({ tone, text, place });
    if (tone !== "error") setTimeout(() => mounted.current && setNote(null), 6000);
  }, []);

  const refresh = useCallback(async () => {
    try {
      // The three are independent: one that has not answered must not be
      // read as "there is none" - it is said, with the reason.
      let stErr = "";
      let polErr = "";
      const [st, pol, bk] = await Promise.all([
        getRetentionStatus().catch((e) => { stErr = String(e?.message || e); return null; }),
        listRetentionPolicies().catch((e) => { polErr = String(e?.message || e); return null; }),
        listBackupsV2().catch(() => null),
      ]);
      if (!mounted.current) return;
      if (st?.status) setStatus(st.status);
      setStatusError(st?.status ? "" : (stErr || "no answer"));
      if (Array.isArray(pol?.policies)) { setPolicies(pol.policies); setPoliciesLoaded(true); }
      setPoliciesError(Array.isArray(pol?.policies) ? "" : (polErr || "no answer"));
      if (Array.isArray(bk?.rows)) setBackups(bk.rows);
    } catch (err) {
      flash("error", String(err?.message || err));
    }
  }, [flash]);

  const loadOptions = useCallback(() => {
    getRetentionOptions()
      .then((o) => { if (mounted.current) { setOptions(o); setOptionsError(""); } })
      .catch((e) => mounted.current && setOptionsError(String(e?.message || e)));
  }, []);

  useEffect(() => {
    refresh();
    loadOptions();
    getRetentionRunsV2(15).then((r) => mounted.current && setRuns(r?.runs || [])).catch(() => {});
    const t = setInterval(refresh, 15000);
    return () => clearInterval(t);
  }, [refresh, loadOptions]);

  // The policy list knows which one is active too, and answers when the
  // status (which measures the disk and the history) has not.
  const active = status?.policy || policies.find((p) => p.is_active) || null;
  // "No policy" is a statement about the edge; only make it once one of the
  // two sources has actually answered.
  const noPolicy = (Boolean(status) || policiesLoaded) && !active;

  /* ---------------------------------------------------------- estimate */
  const requestEstimate = useCallback((draft) => {
    if (estimateTimer.current) clearTimeout(estimateTimer.current);
    estimateTimer.current = setTimeout(async () => {
      // An answer for an older draft must not overwrite a newer one.
      const seq = ++estimateSeq.current;
      try {
        const res = await estimateRetentionPolicy(draft);
        if (!mounted.current || seq !== estimateSeq.current) return;
        setEstimate(res.estimate);
        setEstimateError("");
      } catch (err) {
        if (!mounted.current || seq !== estimateSeq.current) return;
        setEstimate(null);
        setEstimateError(String(err?.message || err));
      }
    }, 350);
  }, []);

  const openEditor = useCallback((policy) => {
    const draft = policy ? JSON.parse(JSON.stringify(policy)) : blankPolicy();
    delete draft.is_active; delete draft.version; delete draft.updated_utc;
    delete draft.created_utc; delete draft.updated_by;
    setEditor(draft);
    setEstimate(null);
    setEstimateError("");
    setEditorError("");
    requestEstimate(draft);
  }, [requestEstimate]);

  const patchDraft = useCallback((fn) => {
    setEditor((prev) => {
      if (!prev) return prev;
      const next = JSON.parse(JSON.stringify(prev));
      fn(next);
      requestEstimate(next);
      return next;
    });
  }, [requestEstimate]);

  /* ----------------------------------------------------------- actions */
  const act = useCallback(async (label, fn, okText) => {
    setBusy(label);
    try {
      const res = await fn();
      await refresh();
      if (okText) flash("ok", typeof okText === "function" ? okText(res) : okText, NOTE_PLACE[label]);
      return res;
    } catch (err) {
      flash("error", String(err?.message || err), NOTE_PLACE[label]);
      return null;
    } finally {
      if (mounted.current) setBusy("");
    }
  }, [refresh, flash]);

  /* A maintenance pass on a real historian takes minutes. Start it in the
     background, then follow status.engine.busy until it lands and report what
     the run actually did. Previously this blocked one HTTP request for the
     whole pass, which the browser aborted at 12 s — the work carried on and the
     operator was told nothing had happened. */
  const runMaintenance = useCallback(async (dryRun) => {
    const label = dryRun ? "dry" : "run";
    setBusy(label);
    try {
      const kick = await runRetentionV2(dryRun, true, true);
      // The engine runs one pass at a time. When its own scheduled pass is
      // already in flight, ours is not queued — say so instead of implying the
      // click did nothing, then follow the pass that IS running.
      if (kick && kick.started === false) {
        flash("ok", "A maintenance pass was already running — following it.");
      }
      const startedAt = Date.now();
      // Poll for up to 60 minutes; the engine caps its own pass well below this.
      for (;;) {
        await new Promise((r) => setTimeout(r, 2000));
        if (!mounted.current) return;
        let st = null;
        try { st = await getRetentionStatus(); } catch { /* keep waiting */ }
        if (st?.status) setStatus(st.status);
        const stillBusy = Boolean(st?.status?.engine?.busy);
        if (!stillBusy && Date.now() - startedAt > 3000) break;
        if (Date.now() - startedAt > 3600000) break;
      }
      const r = await getRetentionRunsV2(15).catch(() => null);
      if (mounted.current && r?.runs) setRuns(r.runs);
      const latest = (r?.runs || [])[0];
      await refresh();
      flash("ok", dryRun
        ? `Preview complete — ${describeSummary(latest?.details)}`
        : `Maintenance complete — ${describeSummary(latest?.details)}`);
    } catch (err) {
      flash("error", String(err?.message || err));
    } finally {
      if (mounted.current) setBusy("");
    }
  }, [refresh, flash]);

  const savePolicy = useCallback(async (activateAfter) => {
    if (!editor) return;
    // Not through act(): its message lands on the page behind this dialog,
    // so a refused save looked like a button that did nothing.
    setBusy("save");
    setEditorError("");
    try {
      await saveRetentionPolicyV2({ ...editor, activate: activateAfter });
      if (!mounted.current) return;
      setEditor(null);
      await refresh();
      flash("ok", activateAfter ? "Policy saved and activated." : "Policy saved.", "policy");
      getRetentionRunsV2(15).then((r) => mounted.current && setRuns(r?.runs || [])).catch(() => {});
    } catch (err) {
      if (mounted.current) setEditorError(`Not saved: ${String(err?.message || err)}`);
    } finally {
      if (mounted.current) setBusy("");
    }
  }, [editor, refresh, flash]);

  const levels = status?.levels || [];
  const db = status?.database || {};
  const disk = status?.disk || {};
  const est = status?.estimate || {};
  const collection = status?.collection || {};

  /* ------------------------------------------------------------ render */
  /* 2026-10-20: preview first, delete only on an explicit confirm. The
     server defaults to a dry run as well, so a mistake on this screen
     cannot turn a preview into a deletion. */
  const runPurge = useCallback(async (reallyDelete) => {
    setBusy("purge");
    setPurgeError("");
    try {
      const res = await purgeData({
        targets: purgeTargets,
        beforeUtc: `${purgeBefore} 00:00:00`,
        scope: purgeScope,
        dryRun: !reallyDelete,
        confirm: !!reallyDelete,
      });
      setPurgePreview(res);
      if (reallyDelete) await refresh();
    } catch (e) {
      setPurgeError(String(e?.message || e));
    } finally {
      setBusy("");
    }
  }, [purgeTargets, purgeBefore, purgeScope, refresh]);

  return (
    <>
      {/* The sizes, above the settings that control them: "your database is
          large" and "here is the switch that keeps it small" belong together. */}
      <CloudSizeStrip status={storage} onRefresh={loadStorage} busy={storageBusy} />
      {/* ---------------------------------------------------- 1. STORAGE */}
      <section className="card">
        <div className="row backup-card-header">
          <h3 className="card-title">Storage</h3>
          <div className="row">
            <button className="btn btn-secondary btn-sm" disabled={!!busy}
              title="Show what maintenance would remove, without changing anything"
              onClick={() => runMaintenance(true)}>
              {busy === "dry" ? "Checking…" : "Preview"}
            </button>
            <button className="btn btn-primary btn-sm" disabled={!editable || !!busy}
              title={noPolicy
                ? "Activate a retention policy first — with none, there is nothing to remove"
                : "Apply the active policy now: roll up and remove data past its keep window"}
              onClick={() => runMaintenance(false)}>
              {busy === "run" ? "Running…" : "Run maintenance now"}
            </button>
          </div>
        </div>

        <div className="table db-overview-table">
          <div className="thead">
            <span>Database</span><span>Full-detail history</span><span>Collecting</span>
            <span>Disk free</span><span>Reclaimable</span>
          </div>
          <div className="trow">
            {/* `status` is null until the first fetch lands; showing 0 B / 0
                readings then reads as "nothing stored", which is the opposite
                of the truth. Say "measuring…" until we actually know. */}
            <span className="db-cell">{status ? fmtBytes(db.size_bytes) : "measuring…"}</span>
            <span className="db-cell">
              {db.raw_rows === null || db.raw_rows === undefined
                ? "measuring…"
                : `${fmtCount(db.raw_rows)} readings`}
              {db.oldest_raw_utc ? ` · from ${fmtTs(db.oldest_raw_utc)}` : ""}
            </span>
            <span className="db-cell">
              {collection.tag_count
                ? `${collection.tag_count} tags @ ${collection.interval_s}s`
                : "—"}
            </span>
            <span className="db-cell">
              {disk.free_bytes ? `${fmtBytes(disk.free_bytes)} (${disk.free_pct}%)` : "—"}
              {disk.emergency ? " ⚠" : ""}
            </span>
            <span className="db-cell">{status ? fmtBytes(db.reclaimable_bytes) : "—"}</span>
          </div>
        </div>

        {noPolicy ? (
          <div className={disk.warn ? "error" : "info-note"} style={{ marginTop: 10 }}>
            <strong>No retention policy is active — nothing is ever deleted.</strong>{" "}
            {status ? (
              <>
                At the current rate this stores about <strong>{fmtBytes(est.per_day_raw_bytes)} per day</strong>
                {est.no_policy_year_bytes ? ` (${fmtBytes(est.no_policy_year_bytes)} per year)` : ""}.
              </>
            ) : null}
            {status?.days_until_full
              ? ` This disk fills in roughly ${Math.round(status.days_until_full)} days.`
              : ""}
            {editable ? " Choose a policy below to keep the detail you need and average the rest." : ""}
          </div>
        ) : null}

        {!status && statusError ? (
          <div className="info-note" style={{ marginTop: 10 }}>
            The storage figures have not answered yet ({statusError}); this page asks again
            every 15 seconds.
            {policiesLoaded
              ? (active
                ? ` The policy list has: "${active.name}" is the active policy.`
                : " The policy list has: no policy is active.")
              : ""}
          </div>
        ) : null}

        {levels.length > 1 ? (
          <div className="table backup-files-table" style={{ marginTop: 10 }}>
            <div className="thead">
              <span>Level</span><span>Kept for</span><span>Stored</span><span>Covers</span><span>Up to date</span>
            </div>
            {levels.map((lv) => (
              <div className="trow" key={lv.key}>
                <span className="db-cell">{lv.label}</span>
                <span className="db-cell">{lv.keep || "—"}</span>
                <span className="db-cell">{fmtCount(lv.rows)}</span>
                <span className="db-cell">
                  {lv.oldest_utc ? `${fmtTs(lv.oldest_utc)} → ${fmtTs(lv.newest_utc)}` : "—"}
                </span>
                <span className="db-cell">
                  {lv.key === "raw"
                    ? "live"
                    : lv.lag_s == null
                      ? "not built yet"
                      : `${fmtAge(lv.lag_s)} behind`}
                  {lv.last_error ? ` ⚠ ${lv.last_error}` : ""}
                </span>
              </div>
            ))}
          </div>
        ) : null}

        {db.reclaimable_bytes > 500e6 ? (
          <div className="info-note" style={{ marginTop: 10 }}>
            Deleted history leaves free space inside the database file; new readings reuse it,
            and it is handed back to the disk at the next start of TrustNode.
            <button className="btn btn-secondary btn-sm" style={{ marginLeft: 10 }}
              disabled={!editable || !!busy}
              onClick={() => setConfirm({
                title: "Compact the database?",
                message: `The database is compacted the next time TrustNode starts (needs about ${fmtBytes((db.size_bytes || 0) * 1.2)} free). Collection is not interrupted until then; that start takes longer - roughly a minute per 2 GB - and the splash says so. After it, free space is handed back online and no further restart is needed.`,
                onConfirm: () => act("compact", compactDatabase, (r) => r?.message || "Compaction will run at the next start."),
              })}>
              {busy === "compact" ? "Requesting…" : "Compact at next start…"}
            </button>
          </div>
        ) : null}

        {status?.compaction_requested || status?.pending_compaction ? (
          <div className="info-note" style={{ marginTop: 10 }}>
            {status?.pending_compaction
              ? "A compacted copy is ready and is applied at the next start - unless the database has newer data by then, in which case it is discarded and the compaction is done at that start instead."
              : "The database will be compacted at the next start of TrustNode. That start takes longer and says so."}
            <button className="btn btn-danger btn-sm" style={{ marginLeft: 10 }} disabled={!editable}
              onClick={() => act("cancelcompact", cancelDatabaseCompaction, "Compaction cancelled.")}>
              Cancel
            </button>
          </div>
        ) : null}

        <PlacedNote note={note} place="storage" />
      </section>

      {/* ----------------------------------------------------- 2. POLICY */}
      <section className="card">
        <div className="row backup-card-header">
          <h3 className="card-title">Retention policy</h3>
          <div className="row">
            <button className="btn btn-primary btn-sm" disabled={!editable} onClick={() => openEditor(null)}>
              New policy…
            </button>
            {active ? (
              <button className="btn btn-danger btn-sm" disabled={!editable || !!busy}
                onClick={() => setConfirm({
                  title: "Turn retention off?",
                  message: "Nothing will be deleted from now on, and the database will grow with every reading. Aggregated history already built is kept.",
                  onConfirm: () => act("deact", deactivateRetentionPolicy, "Retention is off — nothing will be deleted."),
                })}>
                Turn off
              </button>
            ) : null}
          </div>
        </div>

        <p className="muted" style={{ marginTop: 0 }}>
          Keep full detail for as long as you need it, then store averages instead. Older data
          stays available for trends and reports — at a resolution you choose — for up to five years.
        </p>

        <div className="backup-files-table-wrap">
        <div className="table backup-files-table has-row-actions">
          <div className="thead">
            <span>Policy</span><span>Full detail</span><span>Then</span><span>Status</span><span>Actions</span>
          </div>
          {policies.map((p) => {
            const isActive = Boolean(p.is_active);
            return (
              <div className={`trow ${isActive ? "selected-row" : ""}`} key={p.id}>
                <span className="db-cell">{p.name}</span>
                <span className="db-cell">{p.raw?.keep || "—"}</span>
                <span className="db-cell">
                  {(p.tiers || []).length
                    ? (p.tiers || []).map((t) => `${t.resolution} for ${t.keep}`).join(" · ")
                    : "no aggregation"}
                </span>
                <span className="db-cell">
                  {isActive ? <span className="status-pill status-online">Active</span> : "—"}
                </span>
                <span className="row-actions db-actions-cell">
                  {!isActive ? (
                    <button className="btn btn-success btn-sm" disabled={!editable || !!busy}
                      onClick={() => setConfirm({
                        title: `Activate "${p.name}"?`,
                        message: buildActivationWarning(p, status),
                        onConfirm: () => act("activate", () => activateRetentionPolicy(p.id), "Policy activated."),
                      })}>Activate</button>
                  ) : null}
                  <button className="btn btn-secondary btn-sm" disabled={!editable}
                    onClick={() => openEditor(p)}>Edit</button>
                  <button className="btn btn-secondary btn-sm" disabled={!editable}
                    onClick={() => openEditor({ ...p, id: "", name: `${p.name} (copy)` })}>Duplicate</button>
                  {/* Always offered. The server refuses to delete the policy
                      in use, so for that one this turns retention off first -
                      and says so before doing it. */}
                  <button className="btn btn-danger btn-sm" disabled={!editable || !!busy}
                    onClick={() => (isActive
                      ? setConfirm({
                        title: `Delete the active policy "${p.name}"?`,
                        message: "This is the policy in use. Deleting it turns retention off: "
                          + "nothing will be deleted from then on, and the database grows with "
                          + "every reading until another policy is activated.\n\nNo data is "
                          + "removed by deleting a policy.",
                        onConfirm: () => act("del", async () => {
                          await deactivateRetentionPolicy();
                          return deleteRetentionPolicy(p.id);
                        }, "Policy deleted — retention is off."),
                      })
                      : act("del", () => deleteRetentionPolicy(p.id), "Policy deleted."))}>
                    Delete
                  </button>
                </span>
              </div>
            );
          })}
          {!policies.length ? (
            <div className="trow">
              <span className="db-cell">—</span><span className="db-cell">—</span>
              <span className="db-cell">
                {policiesLoaded
                  ? "No policies yet — start from a preset below"
                  : policiesError
                    ? `The policy list has not answered (${policiesError}) — asking again`
                    : "loading…"}
              </span>
              <span className="db-cell">—</span><span className="db-cell">—</span>
            </div>
          ) : null}
        </div>
        </div>

        <PlacedNote note={note} place="policy" />

        {!options && optionsError ? (
          <div className="info-note" style={{ marginTop: 12 }}>
            The presets could not be loaded ({optionsError}). "New policy…" still works.
            <button className="btn btn-secondary btn-sm" style={{ marginLeft: 10 }}
              onClick={loadOptions}>Try again</button>
          </div>
        ) : null}

        {options?.presets?.length ? (
          <div style={{ marginTop: 12 }}>
            <div className="muted" style={{ marginBottom: 6 }}>Start from a preset:</div>
            <div className="retention-preset-grid">
              {options.presets.map((preset) => (
                <div key={preset.id} className="retention-preset">
                  <button className="btn btn-secondary btn-sm" disabled={!editable}
                    onClick={() => openEditor({ ...preset, id: "" })}>
                    {preset.name}
                  </button>
                  {preset.description ? (
                    <div className="muted retention-preset-desc">{preset.description}</div>
                  ) : null}
                  <div className="muted retention-preset-desc">
                    {describePolicyPlain(preset)}
                  </div>
                </div>
              ))}
            </div>
            <div className="muted" style={{ marginTop: 8 }}>
              A preset only fills in the form — nothing changes until you review it and
              choose <strong>Save and activate</strong>.
            </div>
          </div>
        ) : null}
      </section>

      {/* ---------------------------------------------------- 3. BACKUPS */}
      <section className="card">
        <div className="row backup-card-header">
          <h3 className="card-title">Backups</h3>
          <div className="row">
            <button className="btn btn-primary btn-sm" disabled={!editable || !!busy}
              onClick={() => act("bkcfg", () => createBackupV2("config", "manual"),
                (r) => `Settings backup created (${fmtBytes(r?.backup?.size_bytes)}).`)}>
              {busy === "bkcfg" ? "Working…" : "Back up settings"}
            </button>
            <button className="btn btn-secondary btn-sm" disabled={!editable || !!busy}
              onClick={() => setConfirm({
                title: "Back up everything?",
                message: `This copies the whole database including history — about ${fmtBytes(db.size_bytes)}. Collection keeps running.`,
                onConfirm: () => act("bkfull", () => createBackupV2("full", "manual"),
                  (r) => `Full backup created (${fmtBytes(r?.backup?.size_bytes)}).`),
              })}>
              {busy === "bkfull" ? "Working…" : "Back up everything…"}
            </button>
          </div>
        </div>

        <p className="muted" style={{ marginTop: 0 }}>
          <strong>Settings</strong> backups hold your users, gateways, dashboards, alarms,
          report templates and licence — small enough to keep many.{" "}
          <strong>Full</strong> backups add the recorded history.
          {!active
            ? (noPolicy
              ? " Automatic backups are OFF until you turn them on in a retention policy — nothing is written on its own."
              : "")
            : active.backups?.enabled
              ? ` Automatic: settings daily (keeping ${active.backups.config_daily_keep})${
                  active.backups.historian_weekly_keep
                    ? `, full weekly (keeping ${active.backups.historian_weekly_keep})`
                    : ""}.`
              : " Automatic backups are turned off in this policy."}
        </p>

        <PlacedNote note={note} place="backups" />

        {status?.pending_restore ? (
          <div className="info-note" style={{ marginBottom: 10 }}>
            <strong>Restore pending:</strong> {status.pending_restore.filename} will be applied the
            next time TrustNode starts. Your current database is kept as a safety copy first.
            <button className="btn btn-danger btn-sm" style={{ marginLeft: 10 }} disabled={!editable}
              onClick={() => act("cancelrestore", cancelBackupRestore, "Pending restore cancelled.")}>
              Cancel restore
            </button>
          </div>
        ) : null}

        <div className="backup-files-table-wrap">
        <div className="table backup-files-table has-row-actions">
          <div className="thead">
            <span>Created</span><span>Type</span><span>File</span><span>Size</span><span>Actions</span>
          </div>
          {backups.map((b) => (
            <div className="trow" key={b.filename}>
              <span className="db-cell">{fmtTs(b.modified_utc)}</span>
              <span className="db-cell">
                <span className={`status-pill ${b.kind === "config" ? "status-online" : ""}`}>
                  {b.kind === "config" ? "Settings" : b.kind === "safety" ? "Safety copy" : "Full"}
                </span>
              </span>
              <span className="db-cell" title={b.path}>{b.filename}</span>
              <span className="db-cell">{fmtBytes(b.size_bytes)}</span>
              <span className="row-actions db-actions-cell">
                <a className="btn btn-secondary btn-sm" href={backupDownloadUrl(b.filename)}
                   download={b.filename}>Download</a>
                <button className="btn btn-success btn-sm" disabled={!editable || !!busy}
                  onClick={() => setConfirm({
                    title: "Restore this backup?",
                    message: `${b.filename} will replace the current database the next time TrustNode starts. The current database is kept as a safety copy, and you can cancel until then.`,
                    onConfirm: () => act("restore", () => restoreBackupV2(b.filename),
                      (r) => r?.message || "Restore staged."),
                  })}>Restore…</button>
                <button className="btn btn-danger btn-sm" disabled={!editable || !!busy}
                  onClick={() => act("delbk", () => deleteBackupV2(b.filename), "Backup deleted.")}>
                  Delete
                </button>
              </span>
            </div>
          ))}
          {!backups.length ? (
            <div className="trow">
              <span className="db-cell">—</span><span className="db-cell">—</span>
              <span className="db-cell">No backups yet</span>
              <span className="db-cell">—</span><span className="db-cell">—</span>
            </div>
          ) : null}
        </div>
        </div>
      </section>

      {/* ---------------------------------------------------- 4. HISTORY */}
      {runs.length ? (
        <section className="card">
          <h3 className="card-title">Maintenance history</h3>
          <div className="table retention-runs-table">
            <div className="thead"><span>When</span><span>Mode</span><span>Result</span><span>What happened</span></div>
            {runs.slice(0, 12).map((r) => (
              <div className="trow" key={r.id}>
                <span className="db-cell">{fmtTs(r.run_utc)}</span>
                <span className="db-cell">{r.dry_run ? "Preview" : "Applied"}</span>
                <span className="db-cell">{r.status}</span>
                <span className="db-cell">{describeSummary(r.details)}</span>
              </div>
            ))}
          </div>
        </section>
      ) : null}


      {/* ------------------------------------------------ DELETE DATA */}
      {/* 2026-10-20, requested: the customer should be able to really delete
          their own data, local and cloud, to get space back. Retention is a
          policy that decides by age on a schedule; this is the other thing an
          operator needs - "remove this, now". Admin only, and the server
          enforces that again rather than trusting this screen. */}
      {isAdmin ? (
        <section className="card">
          <div className="row" style={{ justifyContent: "space-between", alignItems: "center" }}>
            <h3 style={{ margin: 0 }}>Delete data</h3>
            <span className="hint" style={{ fontSize: "0.8em" }}>
              Permanent. Always shows you the row count first.
            </span>
          </div>

          <div className="row" style={{ gap: 16, flexWrap: "wrap", marginTop: 12 }}>
            <label style={{ minWidth: 190 }}>
              Delete data older than
              <input
                type="date"
                value={purgeBefore}
                onChange={(e) => { setPurgeBefore(e.target.value); setPurgePreview(null); }}
              />
            </label>
            <label style={{ minWidth: 190 }}>
              Where
              <select
                value={purgeScope}
                onChange={(e) => { setPurgeScope(e.target.value); setPurgePreview(null); }}
              >
                <option value="local">This computer</option>
                <option value="cloud">Cloud database</option>
                <option value="both">Both</option>
              </select>
            </label>
          </div>

          <div style={{ marginTop: 12 }}>
            <div className="hint" style={{ fontSize: "0.8em", marginBottom: 6 }}>
              What to delete
            </div>
            <div className="row" style={{ gap: 14, flexWrap: "wrap" }}>
              {PURGE_TARGETS.map((t) => (
                <label key={t.key} className="row" style={{ gap: 6, alignItems: "center" }}>
                  <input
                    type="checkbox"
                    checked={purgeTargets.includes(t.key)}
                    onChange={(e) => {
                      setPurgePreview(null);
                      setPurgeTargets((prev) => (e.target.checked
                        ? [...prev, t.key]
                        : prev.filter((x) => x !== t.key)));
                    }}
                  />
                  <span>{t.label}</span>
                </label>
              ))}
            </div>
          </div>

          {purgeError ? (
            <div className="hint" style={{ color: "var(--danger, #ff6b6b)", marginTop: 10 }}>
              {purgeError}
            </div>
          ) : null}

          {purgePreview ? (
            <div style={{ marginTop: 12, overflowX: "auto" }}>
              <table className="data-table">
                <thead>
                  <tr><th>Data</th><th>This computer</th><th>Cloud</th></tr>
                </thead>
                <tbody>
                  {Object.entries(purgePreview.results || {}).map(([k, v]) => (
                    <tr key={k}>
                      <td>{(PURGE_TARGETS.find((t) => t.key === k) || {}).label || k}</td>
                      <td>
                        {v.error
                          ? `could not be done: ${String(v.error).slice(0, 160)}`
                          : v.local === undefined ? "—" : fmtCount(v.local)}
                      </td>
                      <td>{describePurgeCloud(v.cloud)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <div className="hint" style={{ fontSize: "0.8em", marginTop: 6 }}>
                {purgePreview.dry_run
                  ? `Nothing has been deleted yet. Scope: ${purgePreview.tenant_id}.`
                  : purgePreview.ok === false
                    ? "Part of this could not be deleted — see the row that says why. The rest was deleted."
                    : "Deleted."}
              </div>
            </div>
          ) : null}

          <div className="row" style={{ gap: 8, marginTop: 14 }}>
            <button
              className="btn btn-secondary"
              disabled={busy === "purge" || !purgeBefore || !purgeTargets.length}
              onClick={() => runPurge(false)}
            >
              {busy === "purge" ? "Counting…" : "Preview"}
            </button>
            <button
              className="btn btn-danger"
              disabled={busy === "purge" || !purgePreview || !purgePreview.dry_run
                        || !purgeRowCount(purgePreview)}
              onClick={() => setConfirm({
                title: "Delete data permanently",
                message: `This removes ${fmtCount(purgeRowCount(purgePreview))} row(s) `
                  + `older than ${purgeBefore} from `
                  + `${purgeScope === "both" ? "this computer and the cloud"
                      : purgeScope === "cloud" ? "the cloud database" : "this computer"}.`
                  + "\n\nIt cannot be undone. Only this site's data is affected.",
                onConfirm: () => runPurge(true),
              })}
            >
              Delete permanently
            </button>
          </div>
        </section>
      ) : null}

      {/* ----------------------------------------------------- EDITOR */}
      {editor ? (
        <PolicyEditor
          draft={editor}
          options={options}
          estimate={estimate}
          estimateError={estimateError}
          saveError={editorError}
          busy={busy === "save"}
          onPatch={patchDraft}
          onCancel={() => setEditor(null)}
          onSave={savePolicy}
        />
      ) : null}

      {/* ---------------------------------------------------- CONFIRM */}
      {confirm ? (
        <div className="modal-backdrop">
          <div className="modal-card confirm-card">
            <h3>{confirm.title}</h3>
            <p style={{ whiteSpace: "pre-wrap" }}>{confirm.message}</p>
            <div className="row modal-actions">
              <button className="btn btn-primary" onClick={() => { const fn = confirm.onConfirm; setConfirm(null); fn && fn(); }}>
                Continue
              </button>
              <button className="btn btn-danger" onClick={() => setConfirm(null)}>Cancel</button>
            </div>
          </div>
        </div>
      ) : null}
    </>
  );
}

/* ------------------------------------------------------------ helpers */
function describeSummary(summary) {
  // Guard against any malformed input so a bad legacy row never takes the page down.
  try {
    if (!summary || typeof summary !== "object") return "—";

    // Rows aggregated:
    //   v2 engine  → summary.rollups is an ARRAY of {tier, rows, …}
    //   legacy path → summary.rollups is an OBJECT {minute_upserts, hour_upserts, day_upserts}
    let rolled = 0;
    const rollups = summary.rollups;
    if (Array.isArray(rollups)) {
      rolled = rollups.reduce((a, r) => a + Number(r?.rows || 0), 0);
    } else if (rollups && typeof rollups === "object") {
      // Legacy: sum all numeric values (minute_upserts, hour_upserts, day_upserts)
      rolled = Object.values(rollups).reduce(
        (a, v) => a + (Number.isFinite(Number(v)) ? Number(v) : 0), 0
      );
    }

    // Rows removed:
    //   v2 engine  → summary.prunes is an ARRAY of {tier, deleted, remaining, held_by, …}
    //   legacy path → summary.deletes is an OBJECT {raw_candidates, minute_candidates, …}
    //                 (candidate counts — rows eligible for deletion, not necessarily deleted)
    let pruned = 0;
    const prunes = summary.prunes;
    const legacyDeletes = summary.deletes;
    if (Array.isArray(prunes)) {
      pruned = prunes.reduce((a, p) => a + Number(p?.deleted || 0), 0);
    } else if (legacyDeletes && typeof legacyDeletes === "object") {
      pruned = Object.values(legacyDeletes).reduce(
        (a, v) => a + (Number.isFinite(Number(v)) ? Number(v) : 0), 0
      );
    }

    // held_by is only meaningful for the v2 prunes array.
    const held = Array.isArray(prunes) ? prunes.filter((p) => p?.held_by) : [];

    const parts = [];
    if (rolled) parts.push(`${fmtCount(rolled)} rows aggregated`);
    if (pruned) parts.push(`${fmtCount(pruned)} old readings removed`);

    // Backups:
    //   v2 → summary.backups is an ARRAY of {kind, …}
    //   legacy → may carry a backup_path string (no array)
    if (Array.isArray(summary.backups)) {
      summary.backups.forEach((b) => parts.push(`${b?.kind === "config" ? "settings" : "full"} backup`));
    } else if (summary.backup_path) {
      parts.push("full backup");
    }

    if (held.length) parts.push(held[0].held_by);

    // notes is a v2 field; may be absent or non-array in legacy rows.
    const notesArr = Array.isArray(summary.notes) ? summary.notes : [];
    if (!parts.length && notesArr.length) return notesArr[0];
    return parts.length ? parts.join(", ") : "nothing to do";
  } catch (_) {
    // Malformed row — show a safe placeholder rather than crashing.
    return "—";
  }
}

function buildActivationWarning(policy, status) {
  const raw = policy?.raw?.keep || "";
  const oldest = status?.database?.oldest_raw_utc;
  let msg = `Full-detail readings older than ${raw} will be replaced by averages.`;
  if ((policy?.tiers || []).length) {
    msg += `\n\nKept afterwards: ${(policy.tiers || []).map((t) => `${t.resolution} averages for ${t.keep}`).join(", ")}.`;
  } else {
    msg += "\n\nThis policy has no aggregate levels, so older readings are deleted outright.";
  }
  if (oldest) msg += `\n\nThe oldest reading you have now is from ${fmtTs(oldest)}.`;
  msg += "\n\nNothing is deleted until it has been aggregated, and maintenance runs in small "
       + "batches so collection is not interrupted.";
  return msg;
}

/* ------------------------------------------------------- policy editor */
function PolicyEditor({ draft, options, estimate, estimateError, saveError, busy, onPatch, onCancel, onSave }) {
  const resolutions = options?.resolutions?.length ? options.resolutions : FALLBACK_RESOLUTIONS;
  const aggregates = options?.aggregates || ["avg", "min", "max", "last", "first", "sum"];
  const rawKeep = splitDuration(draft.raw?.keep);

  const total = estimate?.total_bytes;
  const perDay = estimate?.per_day_raw_bytes;

  return (
    <div className="modal-backdrop">
      <div className="modal-card modal-card-wide">
        <h3>{draft.id ? "Edit retention policy" : "New retention policy"}</h3>

        <label>
          Policy name
          <input value={draft.name || ""} onChange={(e) => onPatch((d) => { d.name = e.target.value; })} />
        </label>

        <div className="muted" style={{ margin: "12px 0 6px" }}>
          How long to keep every single reading, and what to store once that window passes.
        </div>
        <div className="muted retention-editor-help">
          Data moves down this list as it ages. The first row is full detail — every
          reading exactly as collected. Each row below replaces it with one value per
          interval (an average, minimum, maximum…), which is far smaller but still
          charts and reports correctly. Data older than the last row is deleted.
          Change any number and the estimated size updates as you type.
          The first row cannot be removed — every policy starts with a full-detail
          window. Make it as short as you need instead; with no rows below it,
          readings older than that window are simply deleted.
        </div>

        <div className="table backup-files-table">
          <div className="thead">
            <span>Age of the data</span><span>What is stored</span><span>Value shown</span>
            <span>Estimated size</span><span></span>
          </div>

          <div className="trow">
            <span className="db-cell">
              Up to{" "}
              <KeepNumber value={rawKeep.n}
                onCommit={(n) => onPatch((d) => { d.raw = { keep: joinDuration(n, rawKeep.unit) }; })} />
              {" "}
              <select style={{ width: 100 }} value={rawKeep.unit}
                onChange={(e) => onPatch((d) => { d.raw = { keep: joinDuration(rawKeep.n, Number(e.target.value)) }; })}>
                {DURATION_UNITS.filter((u) => u.s <= 31536000).map((u) => (
                  <option key={u.s} value={u.s}>{u.label}</option>
                ))}
              </select>
            </span>
            <span className="db-cell"><strong>Every reading (full detail)</strong></span>
            <span className="db-cell">as recorded</span>
            <span className="db-cell">{fmtBytes(estimate?.levels?.find((l) => l.key === "raw")?.bytes)}</span>
            <span className="db-cell muted" title="Every policy starts with a full-detail window. Shorten it instead of removing it.">
              always first
            </span>
          </div>

          {(draft.tiers || []).map((tier, idx) => {
            const keep = splitDuration(tier.keep);
            const lvl = estimate?.levels?.[idx + 1];
            return (
              <div className="trow" key={idx}>
                <span className="db-cell">
                  Up to{" "}
                  <KeepNumber value={keep.n}
                    onCommit={(n) => onPatch((d) => { d.tiers[idx].keep = joinDuration(n, keep.unit); })} />
                  {" "}
                  <select style={{ width: 100 }} value={keep.unit}
                    onChange={(e) => onPatch((d) => { d.tiers[idx].keep = joinDuration(keep.n, Number(e.target.value)); })}>
                    {DURATION_UNITS.map((u) => <option key={u.s} value={u.s}>{u.label}</option>)}
                  </select>
                </span>
                <span className="db-cell">
                  one value every{" "}
                  <select value={tier.resolution}
                    onChange={(e) => onPatch((d) => { d.tiers[idx].resolution = e.target.value; })}>
                    {/* A saved value the list does not offer is still shown as
                        itself, never as the first entry of the list. */}
                    {resolutions.some((r) => r.label === tier.resolution) ? null : (
                      <option value={tier.resolution}>{tier.resolution}</option>
                    )}
                    {resolutions.map((r) => <option key={r.label} value={r.label}>{r.label}</option>)}
                  </select>
                </span>
                <span className="db-cell">
                  <select value={tier.aggregate || "avg"}
                    onChange={(e) => onPatch((d) => { d.tiers[idx].aggregate = e.target.value; })}>
                    {aggregates.map((a) => <option key={a} value={a}>{a}</option>)}
                  </select>
                </span>
                <span className="db-cell">{fmtBytes(lvl?.bytes)}</span>
                <span className="row-actions db-actions-cell">
                  <button className="btn btn-danger btn-sm"
                    onClick={() => onPatch((d) => { d.tiers.splice(idx, 1); })}>Remove</button>
                </span>
              </div>
            );
          })}
        </div>

        <div className="row" style={{ marginTop: 8, justifyContent: "space-between", alignItems: "center" }}>
          <button className="btn btn-secondary btn-sm"
            disabled={(draft.tiers || []).length >= (options?.max_tiers || 6)}
            onClick={() => onPatch((d) => {
              const last = d.tiers[d.tiers.length - 1];
              const nextKeep = last ? splitDuration(last.keep) : { n: 30, unit: 86400 };
              d.tiers.push({
                keep: joinDuration(Math.max(2, nextKeep.n * 4), nextKeep.unit),
                resolution: last ? nextResolution(last.resolution, resolutions) : "1m",
                aggregate: "avg",
              });
            })}>
            + Add a level
          </button>
          <div style={{ textAlign: "right" }}>
            {total != null ? (
              <div><strong>About {fmtBytes(total)}</strong> once it settles</div>
            ) : null}
            {perDay ? (
              <div className="muted" style={{ fontSize: 12 }}>
                without a policy this would grow {fmtBytes(perDay)} every day
              </div>
            ) : null}
          </div>
        </div>

        {estimateError ? (
          <div className="status error" style={{ marginTop: 10 }}>
            The size could not be estimated: {estimateError}
          </div>
        ) : null}

        <details style={{ marginTop: 14 }}>
          <summary style={{ cursor: "pointer" }}>Advanced</summary>
          <div className="trigger-form-grid" style={{ marginTop: 10 }}>
            <label>
              Text tags — keep changes for
              <input value={draft.text_tags?.keep || ""} placeholder="1y"
                onChange={(e) => onPatch((d) => { d.text_tags = { keep: e.target.value }; })} />
            </label>
            <label>
              Housekeeping window (local time)
              <input placeholder="e.g. 01:00-05:00 — leave empty for any time"
                value={draft.maintenance?.window_local || ""}
                onChange={(e) => onPatch((d) => { d.maintenance = { ...(d.maintenance || {}), window_local: e.target.value }; })} />
            </label>
            {/* Deleting the CLOUD copy is a separate decision from deleting
                the local one: local retention already refuses to remove
                anything the cloud has not received, treating the cloud as the
                durable copy. So this is off until somebody turns it on. */}
            <label style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <input type="checkbox" style={{ width: "auto" }}
                checked={Boolean(draft.cloud?.enabled)}
                onChange={(e) => onPatch((d) => { d.cloud = { ...(d.cloud || {}), enabled: e.target.checked }; })} />
              Also delete old data from the cloud database
            </label>
            <label>
              Cloud — keep for
              <input value={draft.cloud?.keep || ""} placeholder="365d"
                disabled={!draft.cloud?.enabled}
                title={draft.cloud?.enabled
                  ? "Cloud rows older than this are deleted, in batches, for this edge's tenant only."
                  : "Turn on cloud deletion first."}
                onChange={(e) => onPatch((d) => { d.cloud = { ...(d.cloud || {}), keep: e.target.value }; })} />
            </label>
            {/* Deletes nothing - returns space retention already freed. */}
            <label style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <input type="checkbox" style={{ width: "auto" }}
                checked={draft.maintenance?.auto_compact !== false}
                onChange={(e) => onPatch((d) => { d.maintenance = { ...(d.maintenance || {}), auto_compact: e.target.checked }; })} />
              Reclaim disk automatically after cleanup
            </label>
            <label>
              Reclaim when this % of the file is dead space
              <input type="number" min="5" max="90"
                value={draft.maintenance?.auto_compact_free_pct ?? 25}
                disabled={draft.maintenance?.auto_compact === false}
                title="Deleted rows leave free pages behind; SQLite reuses them but never shrinks the file. Compacting is what returns the disk."
                onChange={(e) => onPatch((d) => { d.maintenance = { ...(d.maintenance || {}), auto_compact_free_pct: Number(e.target.value) }; })} />
            </label>
            <label>
              Application log — keep for
              <input value={draft.other_data?.app_logs_keep || ""} placeholder="90d"
                onChange={(e) => onPatch((d) => { d.other_data = { ...(d.other_data || {}), app_logs_keep: e.target.value }; })} />
            </label>
            <label>
              Report files — keep for
              <input value={draft.other_data?.reports_files_keep || ""} placeholder="2y"
                onChange={(e) => onPatch((d) => { d.other_data = { ...(d.other_data || {}), reports_files_keep: e.target.value }; })} />
            </label>
            <label style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <input type="checkbox" style={{ width: "auto" }}
                checked={draft.backups?.enabled !== false}
                onChange={(e) => onPatch((d) => { d.backups = { ...(d.backups || {}), enabled: e.target.checked }; })} />
              Automatic backups
            </label>
            <label>
              Daily settings backups to keep
              <input type="number" min="0" max="365" value={draft.backups?.config_daily_keep ?? 14}
                onChange={(e) => onPatch((d) => { d.backups = { ...(d.backups || {}), config_daily_keep: Number(e.target.value) }; })} />
            </label>
            <label>
              Weekly full backups to keep (0 = off)
              <input type="number" min="0" max="52" value={draft.backups?.historian_weekly_keep ?? 0}
                onChange={(e) => onPatch((d) => { d.backups = { ...(d.backups || {}), historian_weekly_keep: Number(e.target.value) }; })} />
            </label>
            <label>
              Backup folder (empty = alongside the database)
              <input value={draft.backups?.location || ""}
                onChange={(e) => onPatch((d) => { d.backups = { ...(d.backups || {}), location: e.target.value }; })} />
            </label>
          </div>
        </details>

        {saveError ? (
          <div className="status error" style={{ marginTop: 10 }}>{saveError}</div>
        ) : null}

        {/* Save is no longer held back by the estimate: an estimate that timed
            out on a big store said nothing about the policy, and it left both
            buttons dead. The server checks the policy on save and its answer
            is shown here. */}
        <div className="row modal-actions" style={{ marginTop: 14 }}>
          <button className="btn btn-primary" disabled={busy}
            onClick={() => onSave(true)}>
            {busy ? "Saving…" : "Save and activate"}
          </button>
          <button className="btn btn-secondary" disabled={busy}
            onClick={() => onSave(false)}>Save only</button>
          <button className="btn btn-danger" onClick={onCancel}>Cancel</button>
        </div>
      </div>
    </div>
  );
}

function nextResolution(current, resolutions) {
  const idx = resolutions.findIndex((r) => r.label === current);
  if (idx >= 0 && idx + 1 < resolutions.length) {
    // step to the next resolution that is a whole multiple of the current one
    const cur = resolutions[idx].seconds;
    for (let i = idx + 1; i < resolutions.length; i += 1) {
      if (resolutions[i].seconds % cur === 0) return resolutions[i].label;
    }
  }
  return "1h";
}
