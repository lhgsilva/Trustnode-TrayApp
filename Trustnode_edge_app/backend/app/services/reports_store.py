"""Persistence layer for the reporting module.

Owns CRUD over the SQLite tables `report_templates`, `scheduled_reports`,
`generated_reports` introduced in `app_store.py`. Kept in its own module so
the existing AppStore stays focused on historian / configuration concerns.

The data shapes deliberately mirror the JSON the frontend already produces
(see `App.jsx` `sanitizeReportTemplates` / `sanitizeScheduledReports`) so the
Reporting and Scheduled Reports UIs don't need to be rewritten end-to-end —
they only swap the persistence call from bootstrap-PUT to the new endpoints.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app.tenant import get_current_tenant


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _resolve_db_path() -> Path:
    # 2026-08-22: honour TRUSTNODE_APP_STORE_PATH first, exactly like AppStore
    # does. Without it a deployment that pins the store file (the packaged
    # --boot-probe, any test harness) had AppStore create report_templates in
    # one file while this store read another, and every /api/reports/* call
    # answered 500 with "no such table".
    explicit = os.environ.get("TRUSTNODE_APP_STORE_PATH", "").strip()
    if explicit:
        return Path(explicit)
    base = os.environ.get("TRUSTNODE_DATA_DIR", "").strip()
    if base:
        return Path(base) / "trustnode_app_store.db"
    return Path.home() / ".trustnode_edge" / "data" / "trustnode_app_store.db"


def _resolve_reports_dir() -> Path:
    # Operator 2026-06-18: honor app_settings.directories.reports first.
    try:
        from app.routers.directories import resolve_directory
        out = resolve_directory("reports", create=True)
        if out and Path(out).exists():
            return Path(out)
    except Exception:
        pass
    base = os.environ.get("TRUSTNODE_DATA_DIR", "").strip()
    if base:
        out = Path(base) / "reports"
    else:
        out = Path.home() / ".trustnode_edge" / "data" / "reports"
    out.mkdir(parents=True, exist_ok=True)
    return out


class _TimedWriteLock:
    """The reports store's write lock, with a bound and an announcement.

    2026-11-03. Bound: a writer that cannot get the lock in WRITE_LOCK_WAIT_S
    raises StoreBusy (an OperationalError, mapped to 503 by the API) instead
    of queuing without limit on a request thread. Announcement: a block that
    completes without an exception publishes `reports_changed` on the live
    stream, so the Reports pages refresh when something changed rather than
    polling every 15 s. Every template, schedule and generated-report write
    goes through this lock, so nothing is missed and nothing is listed twice.
    """
    WRITE_LOCK_WAIT_S = 6.0

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def __enter__(self):
        if not self._lock.acquire(timeout=self.WRITE_LOCK_WAIT_S):
            from app.services.app_store import StoreBusy
            raise StoreBusy(
                "the reports store is busy - another task has been holding its writer. "
                "Nothing was changed; try again in a moment. If it keeps happening, the "
                "backend.log lines tagged [trustnode][lock-watchdog] name the task holding it.")
        return self

    def __exit__(self, exc_type, exc, tb):
        self._lock.release()
        if exc_type is None:
            _announce_reports_changed()
        return False


def _announce_reports_changed() -> None:
    """Tell every open UI that the report lists changed. Best effort."""
    try:
        from app.state import plc_manager
        plc_manager.fanout_threadsafe({"type": "reports_changed", "at": time.time()})
    except Exception:
        pass



def _now_text_utc() -> str:
    from datetime import datetime as _dt, timezone as _tz
    return _dt.now(_tz.utc).strftime("%Y-%m-%d %H:%M:%S")

class ReportsStore:
    """CRUD for templates, schedules, and generated report records.

    Read methods do not hold a Python lock (SQLite WAL handles concurrent
    readers). Writes briefly hold an internal lock so the upsert + audit row
    pattern stays atomic across threads.
    """

    def __init__(self) -> None:
        # Operator 2026-06-18 (boot fix): __init__ must NOT call
        # _resolve_reports_dir(). That helper resolves the reports
        # directory via app.routers.directories.resolve_directory(),
        # which calls app_store.get_bootstrap() — and get_bootstrap is
        # blocked behind app_store._lock during boot when background
        # threads (cloud config sync, mirror, retention scheduler) are
        # contending. On a machine where Supabase pool is exhausted
        # those threads hang, the lock never frees, ReportsStore.__init__
        # hangs past the tray's 90s startup grace window, and the
        # customer sees "Backend not healthy" with no obvious cause.
        #
        # New shape: db_path resolves from env vars only (no app_store
        # touch). reports_dir is resolved lazily on first access via
        # the `reports_dir` property. Same pattern PowerManager uses.
        self.db_path = _resolve_db_path()
        self._reports_dir: Path | None = None
        self._write_lock = _TimedWriteLock()

    @property
    def reports_dir(self) -> Path:
        """Lazy reports-directory resolver. Caches the first successful
        result. Falls back to the env/home default if the operator
        override read fails (e.g. app_store lock still held)."""
        if self._reports_dir is not None:
            return self._reports_dir
        try:
            out = _resolve_reports_dir()
        except Exception:
            # Fall back to the default — never block report writes on
            # a transient app_store lock.
            base = os.environ.get("TRUSTNODE_DATA_DIR", "").strip()
            out = (Path(base) / "reports") if base else (Path.home() / ".trustnode_edge" / "data" / "reports")
            try:
                out.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
        self._reports_dir = out
        return out

    # --- connection ---
    def _connect(self) -> sqlite3.Connection:
        # 2026-11-03: 4 s, not 10. A write that cannot get SQLite's lock in
        # that time is refused with the reason (main.py maps a locked
        # database to 503) rather than holding a request thread.
        conn = sqlite3.connect(str(self.db_path), timeout=4.0)
        conn.row_factory = sqlite3.Row
        # 2026-12-08: report_templates / scheduled_reports live in
        # trustnode_config.db (config_store); generated_reports stays here.
        from app.services.config_store import attach_config
        attach_config(conn, str(self.db_path))
        return conn

    def _connect_read(self) -> sqlite3.Connection:
        """A READ-ONLY connection with a short busy timeout.

        2026-09-30: every call here used the read/write connection above, whose
        busy timeout is 10s. This store shares one file with the historian - a
        multi-gigabyte database under constant write load - so listing report
        templates could sit behind the writer for longer than the UI's 12s
        request budget. The page then reported "Failed to load templates:
        signal is aborted without reason" at every start-up and an operator
        had to reload the app until it happened to win the race.

        Read-only at the driver level (no upgrade to a write lock is possible)
        and capped at 3s, the same rule AppStore._connect_readonly already
        applies for exactly this reason.
        """
        try:
            conn = sqlite3.connect("file:%s?mode=ro" % str(self.db_path).replace("\\", "/"),
                                   uri=True, timeout=3.0)
        except sqlite3.OperationalError:
            # First boot: the file may not exist yet, and mode=ro will not
            # create it. Fall back so a fresh install still answers.
            return self._connect()
        conn.row_factory = sqlite3.Row
        from app.services.config_store import attach_config
        attach_config(conn, str(self.db_path))
        return conn

    # --- templates ---
    def list_templates(self, tenant_id: str | None = None) -> list[dict[str, Any]]:
        tid = (tenant_id or get_current_tenant() or "default").strip() or "default"
        with self._connect_read() as conn:
            rows = conn.execute(
                "SELECT id, name, description, definition_json, created_utc, updated_utc, created_by "
                "FROM report_templates WHERE tenant_id = ? ORDER BY updated_utc DESC",
                (tid,),
            ).fetchall()
        return [self._row_to_template(r) for r in rows]

    def get_template(self, template_id: str, tenant_id: str | None = None) -> dict[str, Any] | None:
        tid = (tenant_id or get_current_tenant() or "default").strip() or "default"
        with self._connect_read() as conn:
            row = conn.execute(
                "SELECT id, name, description, definition_json, created_utc, updated_utc, created_by "
                "FROM report_templates WHERE tenant_id = ? AND id = ?",
                (tid, str(template_id)),
            ).fetchone()
        return self._row_to_template(row) if row else None

    def upsert_template(
        self,
        template: dict[str, Any],
        tenant_id: str | None = None,
        created_by: str | None = None,
    ) -> dict[str, Any]:
        tid = (tenant_id or get_current_tenant() or "default").strip() or "default"
        tpl_id = str(template.get("id") or "").strip() or _new_id("tpl")
        name = str(template.get("name") or "").strip() or "Untitled report"
        description = str(template.get("description") or "")
        definition = template.get("definition") or template.get("sections") or template.get("filters") or {}
        if isinstance(definition, list):
            # Accept the simpler array-of-sections shape.
            definition = {"sections": definition}
        if not isinstance(definition, dict):
            definition = {}
        definition_json = json.dumps(definition, ensure_ascii=False, separators=(",", ":"))
        now = _utc_now()
        author = (created_by or "").strip() or None
        with self._write_lock:
            with self._connect() as conn:
                existing = conn.execute(
                    "SELECT id, created_utc FROM report_templates WHERE tenant_id = ? AND id = ?",
                    (tid, tpl_id),
                ).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE report_templates SET name = ?, description = ?, definition_json = ?, updated_utc = ? "
                        "WHERE tenant_id = ? AND id = ?",
                        (name, description, definition_json, now, tid, tpl_id),
                    )
                    created_utc = str(existing["created_utc"] or now)
                else:
                    conn.execute(
                        "INSERT INTO report_templates (id, tenant_id, name, description, definition_json, "
                        "created_utc, updated_utc, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (tpl_id, tid, name, description, definition_json, now, now, author),
                    )
                    created_utc = now
                conn.commit()
        # Best-effort mirror to Supabase so the Lite app sees new/edited
        # templates without a full bootstrap fetch. Never fail the local
        # save on a cloud hiccup.
        try:
            self._mirror_template_to_cloud(
                tenant_id=tid, tpl_id=tpl_id, name=name, description=description,
                definition_json=definition_json, created_utc=created_utc,
                updated_utc=now, author=author,
            )
        except Exception:
            pass
        return {
            "id": tpl_id,
            "name": name,
            "description": description,
            "definition": definition,
            "created_utc": created_utc,
            "updated_utc": now,
            "created_by": author,
        }

    def _mirror_template_to_cloud(self, *, tenant_id: str, tpl_id: str, name: str,
                                   description: str, definition_json: str,
                                   created_utc: str, updated_utc: str,
                                   author: str | None) -> None:
        """Push a freshly-saved report template into Supabase.

        Runs in a background thread so the local save doesn't block on a
        cloud round-trip (same pattern as `_mirror_config_doc_to_cloud`).
        """
        # 2026-10-20: this said `from .app_store import app_store` and that
        # name does not exist - the module defines the CLASS AppStore and
        # the singleton lives in app.state. So both mirror paths raised
        # ImportError on their first line and every template push was
        # swallowed by the caller's except. Supabase held 1 template while
        # two edges held 15 and 269, and Lite's Templates tab was empty.
        from app.state import app_store  # late import to avoid a cycle
        try:
            cloud = app_store._get_cloud_database_target()  # noqa: SLF001
        except Exception:
            cloud = None
        if not cloud:
            return

        kwargs = {
            "id": tpl_id, "tenant_id": tenant_id, "name": name,
            "description": description, "definition_json": definition_json,
            "created_utc": created_utc, "updated_utc": updated_utc,
            "author": author,
        }

        def _do_upsert() -> None:
            try:
                from sqlalchemy import text  # type: ignore
                schema = str(cloud.get("schema") or "public")
                engine, _ = app_store._get_or_create_cloud_engine(cloud, schema)  # noqa: SLF001
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO "{schema}"."report_templates"
                              (id, tenant_id, name, description, definition_json, created_utc, updated_utc, created_by)
                            VALUES
                              (:id, :tenant_id, :name, :description, CAST(:definition_json AS jsonb),
                               :created_utc, :updated_utc, :author)
                            ON CONFLICT (tenant_id, id) DO UPDATE SET
                              name            = EXCLUDED.name,
                              description     = EXCLUDED.description,
                              definition_json = EXCLUDED.definition_json,
                              updated_utc     = EXCLUDED.updated_utc,
                              created_by      = EXCLUDED.created_by
                            """
                        ),
                        kwargs,
                    )
            except Exception:
                pass

        try:
            import threading
            threading.Thread(target=_do_upsert, name="tn-mirror-report-template",
                             daemon=True).start()
        except Exception:
            pass

    def reconcile_templates_to_cloud(self, tenant_id: str | None = None) -> int:
        """Bulk-push every local report_template row to Supabase.

        The per-save mirror (`_mirror_template_to_cloud`) can drop writes
        when the cloud target is unreachable at the moment of save. This
        catch-up runs on backend startup and re-upserts everything so the
        Lite app doesn't keep showing yesterday's template list after a
        local edit cycle. Idempotent — uses ON CONFLICT DO UPDATE.

        Returns the count of templates attempted.
        """
        from app.state import app_store  # late import to avoid a cycle
        try:
            cloud = app_store._get_cloud_database_target()  # noqa: SLF001
        except Exception:
            cloud = None
        if not cloud:
            # The caller logs the zero; say WHICH reason it was so the two
            # cases (no target vs rows failing) are distinguishable.
            import logging
            logging.getLogger("trustnode.mirror").warning(
                "report template mirror: no cloud database target resolved "
                "for this edge's scope")
            return 0
        with self._connect() as conn:
            if tenant_id:
                rows = conn.execute(
                    "SELECT id, tenant_id, name, description, definition_json, created_utc, updated_utc, created_by "
                    "FROM report_templates WHERE tenant_id = ?",
                    (str(tenant_id),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, tenant_id, name, description, definition_json, created_utc, updated_utc, created_by "
                    "FROM report_templates"
                ).fetchall()
        if not rows:
            return 0
        try:
            from sqlalchemy import text  # type: ignore
            schema = str(cloud.get("schema") or "public")
            engine, _ = app_store._get_or_create_cloud_engine(cloud, schema)  # noqa: SLF001
        except Exception:
            return 0
        upserted = 0
        failed: list[str] = []
        for r in rows:
            try:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO "{schema}"."report_templates"
                              (id, tenant_id, name, description, definition_json, created_utc, updated_utc, created_by)
                            VALUES
                              (:id, :tenant_id, :name, :description, CAST(:definition_json AS jsonb),
                               :created_utc, :updated_utc, :author)
                            ON CONFLICT (tenant_id, id) DO UPDATE SET
                              name            = EXCLUDED.name,
                              description     = EXCLUDED.description,
                              definition_json = EXCLUDED.definition_json,
                              updated_utc     = EXCLUDED.updated_utc,
                              created_by      = EXCLUDED.created_by
                            """
                        ),
                        {
                            "id": str(r["id"]),
                            "tenant_id": str(r["tenant_id"]),
                            "name": str(r["name"] or ""),
                            "description": str(r["description"] or ""),
                            "definition_json": str(r["definition_json"] or "{}"),
                            "created_utc": str(r["created_utc"] or _utc_now()),
                            "updated_utc": str(r["updated_utc"] or _utc_now()),
                            "author": str(r["created_by"] or "") or None,
                        },
                    )
                upserted += 1
            except Exception as exc:  # noqa: BLE001
                # Skip one bad row; keep going for the rest - but SAY so.
                # Silently swallowing this is how Supabase sat on one
                # template while the edge held fifteen (2026-10-17).
                failed.append("%s: %s" % (type(exc).__name__, str(exc)[:120]))
                continue
        if failed:
            import logging
            logging.getLogger("trustnode.mirror").warning(
                "report template mirror: %d of %d row(s) failed; first: %s",
                len(failed), len(rows), failed[0])
        return upserted

    def seed_demo_templates(self, tenant_id: str, created_by: str = "system") -> int:
        """Install the 5 demo report templates for a tenant if it doesn't
        already own them. Used to give customers a visible "look what the
        analytics tools can do" set the first time they reach the Reporting
        page. Idempotent — we key each demo by a stable id, so a re-run
        won't duplicate or overwrite a user-customised copy."""
        tid = str(tenant_id or "default").strip() or "default"
        demos = _build_demo_templates()
        installed = 0
        with self._write_lock:
            with self._connect() as conn:
                for tpl in demos:
                    tpl_id = str(tpl["id"])
                    existing = conn.execute(
                        "SELECT 1 FROM report_templates WHERE tenant_id = ? AND id = ?",
                        (tid, tpl_id),
                    ).fetchone()
                    if existing:
                        continue
                    now = _utc_now()
                    conn.execute(
                        "INSERT INTO report_templates (id, tenant_id, name, description, definition_json, "
                        "created_utc, updated_utc, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            tpl_id, tid, str(tpl["name"]), str(tpl.get("description") or ""),
                            json.dumps(tpl["definition"], ensure_ascii=False, separators=(",", ":")),
                            now, now, created_by,
                        ),
                    )
                    installed += 1
                conn.commit()
        return installed

    def delete_template(self, template_id: str, tenant_id: str | None = None) -> bool:
        tid = (tenant_id or get_current_tenant() or "default").strip() or "default"
        with self._write_lock:
            with self._connect() as conn:
                cur = conn.execute(
                    "DELETE FROM report_templates WHERE tenant_id = ? AND id = ?",
                    (tid, str(template_id)),
                )
                conn.commit()
        return cur.rowcount > 0

    @staticmethod
    def _row_to_template(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if not row:
            return None
        try:
            definition = json.loads(str(row["definition_json"] or "{}"))
        except Exception:
            definition = {}
        return {
            "id": str(row["id"]),
            "name": str(row["name"] or ""),
            "description": str(row["description"] or ""),
            "definition": definition,
            "created_utc": str(row["created_utc"] or ""),
            "updated_utc": str(row["updated_utc"] or ""),
            "created_by": str(row["created_by"] or "") or None,
        }

    # --- schedules ---
    def list_schedules(self, tenant_id: str | None = None) -> list[dict[str, Any]]:
        tid = (tenant_id or get_current_tenant() or "default").strip() or "default"
        with self._connect_read() as conn:
            rows = conn.execute(
                "SELECT * FROM scheduled_reports WHERE tenant_id = ? ORDER BY updated_utc DESC",
                (tid,),
            ).fetchall()
        return [self._row_to_schedule(r) for r in rows]

    def list_enabled_schedules_all_tenants(self) -> list[dict[str, Any]]:
        """Used by the scheduler daemon: enumerate every enabled schedule
        across tenants in one pass (no tenant filter)."""
        with self._connect_read() as conn:
            rows = conn.execute(
                "SELECT * FROM scheduled_reports WHERE enabled = 1"
            ).fetchall()
        return [self._row_to_schedule(r) for r in rows]

    def get_schedule(self, schedule_id: str, tenant_id: str | None = None) -> dict[str, Any] | None:
        tid = (tenant_id or get_current_tenant() or "default").strip() or "default"
        with self._connect_read() as conn:
            row = conn.execute(
                "SELECT * FROM scheduled_reports WHERE tenant_id = ? AND id = ?",
                (tid, str(schedule_id)),
            ).fetchone()
        return self._row_to_schedule(row) if row else None

    def upsert_schedule(
        self,
        schedule: dict[str, Any],
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        tid = (tenant_id or get_current_tenant() or "default").strip() or "default"
        sid = str(schedule.get("id") or "").strip() or _new_id("sch")
        name = str(schedule.get("name") or "").strip() or "Untitled schedule"
        template_id = str(schedule.get("template_id") or "").strip()
        enabled = 1 if bool(schedule.get("enabled", True)) else 0
        trigger_mode = str(schedule.get("trigger_mode") or "time").strip().lower()
        # "cycle" runs from a START condition going true to a STOP condition
        # going true, and the report covers exactly that window.
        if trigger_mode not in {"time", "tag", "both", "cycle"}:
            trigger_mode = "time"
        stop_conditions = schedule.get("stop_conditions")
        stop_conditions = stop_conditions if isinstance(stop_conditions, list) else []
        stop_logic = str(schedule.get("stop_condition_logic") or "all").strip().lower()
        if stop_logic not in {"all", "any"}:
            stop_logic = "all"
        id_tag = str(schedule.get("id_tag") or "").strip()
        file_name_pattern = str(schedule.get("file_name_pattern") or "").strip()
        # Divides a cycle run into segments. Listed in BOTH statements below:
        # this upsert rebuilds the row column by column, and a field missing
        # from either one saves cleanly and then vanishes.
        segment_tag = str(schedule.get("segment_tag") or "").strip()
        template_ids = [str(t).strip() for t in (schedule.get("template_ids") or [])
                        if str(t or "").strip()]
        output_path = str(schedule.get("output_path") or "").strip()
        # 2026-10-23: ordered destination rules. Listed in BOTH statements
        # below for the reason written above - a field missing from either
        # saves cleanly and then vanishes.
        destination_rules = schedule.get("destination_rules")
        destination_rules = destination_rules if isinstance(destination_rules, list) else []
        # 2026-10-27: operator-defined columns for the Generated Reports
        # list. Same rule as above - named in BOTH statements below or it
        # saves cleanly and then vanishes.
        report_columns = schedule.get("report_columns")
        report_columns = report_columns if isinstance(report_columns, list) else []
        # Default ON: re-opening a cycle while the start bit is still high was
        # the bug, not the feature.
        start_edge = 0 if schedule.get("start_edge") is False else 1
        # 2026-11-17: how a cycle ends and what a start that drops before the
        # stop means (services/trigger_cycles.py). Named in BOTH statements.
        cycle_end = str(schedule.get("cycle_end") or "").strip().lower()
        if cycle_end not in {"", "start_false", "stop", "next_start"}:
            cycle_end = ""
        start_drop = str(schedule.get("start_drop") or "").strip().lower()
        if start_drop not in {"", "ignore", "end", "discard"}:
            start_drop = ""
        segment_gateway = str(schedule.get("segment_gateway") or "").strip()
        recurrence = str(schedule.get("recurrence") or "daily").strip().lower()
        if recurrence not in {"daily", "weekly", "monthly", "hourly"}:
            recurrence = "daily"
        hour = max(0, min(23, int(schedule.get("hour") if schedule.get("hour") is not None else 8)))
        minute = max(0, min(59, int(schedule.get("minute") if schedule.get("minute") is not None else 0)))
        dow = schedule.get("day_of_week")
        dow = int(dow) if dow is not None and str(dow).strip() != "" else None
        dom = schedule.get("day_of_month")
        dom = int(dom) if dom is not None and str(dom).strip() != "" else None
        tag_conditions = schedule.get("tag_conditions") or []
        if not isinstance(tag_conditions, list):
            tag_conditions = []
        condition_logic = str(schedule.get("condition_logic") or "all").strip().lower()
        if condition_logic not in {"all", "any"}:
            condition_logic = "all"
        deliver_email = 1 if bool(schedule.get("deliver_email", False)) else 0
        recipients = schedule.get("recipients")
        if isinstance(recipients, str):
            recipients = [x.strip() for x in recipients.replace(",", ";").split(";") if x.strip()]
        if not isinstance(recipients, list):
            recipients = []
        email_subject = str(schedule.get("email_subject") or "")
        email_body = str(schedule.get("email_body") or "")
        email_profile_id = str(schedule.get("email_profile_id") or "")
        fmt = str(schedule.get("format") or "pdf").strip().lower()
        if fmt not in {"pdf"}:
            fmt = "pdf"
        require_gateway_running = 1 if bool(schedule.get("require_gateway_running", False)) else 0
        # Attachment flags: PDF defaults on (back-compat), CSV/TXT opt-in.
        attach_pdf = 1 if bool(schedule.get("attach_pdf", True)) else 0
        attach_csv = 1 if bool(schedule.get("attach_csv", False)) else 0
        attach_txt = 1 if bool(schedule.get("attach_txt", False)) else 0
        now = _utc_now()
        with self._write_lock:
            with self._connect() as conn:
                existing = conn.execute(
                    "SELECT id, created_utc, last_run_utc FROM scheduled_reports WHERE tenant_id = ? AND id = ?",
                    (tid, sid),
                ).fetchone()
                if existing:
                    conn.execute(
                        """
                        UPDATE scheduled_reports SET
                          name = ?, template_id = ?, enabled = ?, trigger_mode = ?,
                          recurrence = ?, hour = ?, minute = ?, day_of_week = ?, day_of_month = ?,
                          tag_conditions_json = ?, condition_logic = ?,
                          deliver_email = ?, recipients_json = ?, email_subject = ?, email_body = ?,
                          email_profile_id = ?, format = ?, require_gateway_running = ?,
                          attach_pdf = ?, attach_csv = ?, attach_txt = ?,
                          stop_conditions_json = ?, stop_condition_logic = ?,
                          id_tag = ?, file_name_pattern = ?,
                          segment_tag = ?, segment_gateway = ?,
                          template_ids_json = ?, output_path = ?,
                          start_edge = ?, destination_rules_json = ?,
                          report_columns_json = ?, cycle_end = ?, start_drop = ?,
                          updated_utc = ?
                        WHERE tenant_id = ? AND id = ?
                        """,
                        (
                            name, template_id, enabled, trigger_mode,
                            recurrence, hour, minute, dow, dom,
                            json.dumps(tag_conditions, ensure_ascii=False),
                            condition_logic, deliver_email,
                            json.dumps(recipients, ensure_ascii=False),
                            email_subject, email_body, email_profile_id, fmt,
                            require_gateway_running,
                            attach_pdf, attach_csv, attach_txt,
                            json.dumps(stop_conditions, ensure_ascii=False),
                            stop_logic, id_tag, file_name_pattern,
                            segment_tag, segment_gateway,
                            json.dumps(template_ids, ensure_ascii=False), output_path,
                            start_edge,
                            json.dumps(destination_rules, ensure_ascii=False),
                            # 2026-10-30: this value was MISSING while the SET
                            # list above assigned report_columns_json, so the
                            # statement wanted 35 bindings and got 34. Every
                            # edit of an existing schedule raised
                            # sqlite3.ProgrammingError -> HTTP 500, while
                            # CREATING one worked, because the INSERT below
                            # does supply it. On the customer's machine that
                            # meant the destination they were trying to set
                            # never saved, so reports kept being written to
                            # the previous path - which read as "the reports
                            # are not generated correctly", not as a failed
                            # save. The comment at the top of this method
                            # warns about exactly this and was not enough;
                            # scripts/test_reports_schedule_roundtrip.py now
                            # edits a saved schedule so the two statements
                            # cannot drift again.
                            json.dumps(report_columns, ensure_ascii=False),
                            cycle_end, start_drop,
                            now,
                            tid, sid,
                        ),
                    )
                    created_utc = str(existing["created_utc"] or now)
                else:
                    conn.execute(
                        """
                        INSERT INTO scheduled_reports (
                          id, tenant_id, name, template_id, enabled, trigger_mode,
                          recurrence, hour, minute, day_of_week, day_of_month,
                          tag_conditions_json, condition_logic,
                          deliver_email, recipients_json, email_subject, email_body,
                          email_profile_id, format, require_gateway_running,
                          attach_pdf, attach_csv, attach_txt,
                          stop_conditions_json, stop_condition_logic,
                          id_tag, file_name_pattern,
                          segment_tag, segment_gateway,
                          template_ids_json, output_path, start_edge,
                          destination_rules_json, report_columns_json,
                          cycle_end, start_drop,
                          created_utc, updated_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            sid, tid, name, template_id, enabled, trigger_mode,
                            recurrence, hour, minute, dow, dom,
                            json.dumps(tag_conditions, ensure_ascii=False),
                            condition_logic, deliver_email,
                            json.dumps(recipients, ensure_ascii=False),
                            email_subject, email_body,
                            email_profile_id, fmt, require_gateway_running,
                            attach_pdf, attach_csv, attach_txt,
                            json.dumps(stop_conditions, ensure_ascii=False),
                            stop_logic, id_tag, file_name_pattern,
                            segment_tag, segment_gateway,
                            json.dumps(template_ids, ensure_ascii=False), output_path,
                            start_edge,
                            json.dumps(destination_rules, ensure_ascii=False),
                            json.dumps(report_columns, ensure_ascii=False),
                            cycle_end, start_drop,
                            now, now,
                        ),
                    )
                    created_utc = now
                conn.commit()
        return self.get_schedule(sid, tenant_id=tid) or {}

    def delete_schedule(self, schedule_id: str, tenant_id: str | None = None) -> bool:
        tid = (tenant_id or get_current_tenant() or "default").strip() or "default"
        with self._write_lock:
            with self._connect() as conn:
                cur = conn.execute(
                    "DELETE FROM scheduled_reports WHERE tenant_id = ? AND id = ?",
                    (tid, str(schedule_id)),
                )
                conn.commit()
        return cur.rowcount > 0

    def set_cycle_state(self, schedule_id: str, started_utc: str,
                        report_id: str = "", segments_json: str | None = None) -> None:
        """Remember (or clear) the cycle a schedule is currently inside.

        Held in the row rather than in memory so a restart mid-cycle does not
        silently drop it - the report would then cover the wrong window, which
        is worse than not producing one.
        """
        with self._write_lock:
            with self._connect() as conn:
                if segments_json is None:
                    conn.execute(
                        "UPDATE scheduled_reports SET cycle_started_utc = ?, "
                        "cycle_report_id = ? WHERE id = ?",
                        (str(started_utc or ""), str(report_id or ""), str(schedule_id)),
                    )
                else:
                    conn.execute(
                        "UPDATE scheduled_reports SET cycle_started_utc = ?, "
                        "cycle_report_id = ?, cycle_segments_json = ? WHERE id = ?",
                        (str(started_utc or ""), str(report_id or ""),
                         str(segments_json or "[]"), str(schedule_id)),
                    )
                conn.commit()

    def mark_schedule_run(
        self,
        schedule_id: str,
        last_run_utc: str,
        status: str,
        error: str | None = None,
        next_run_utc: str | None = None,
    ) -> None:
        with self._write_lock:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE scheduled_reports SET last_run_utc = ?, next_run_utc = ?, "
                    "last_status = ?, last_error = ? WHERE id = ?",
                    (last_run_utc, next_run_utc, status, (error or None), str(schedule_id)),
                )
                conn.commit()

    @staticmethod
    def _row_to_schedule(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if not row:
            return None

        # The cycle columns are added by a migration, so a row read from a
        # database that predates it simply does not have them. Missing means
        # "not configured", never an error.
        def _row_text(name: str, fallback: str = "") -> str:
            try:
                return str(row[name] or fallback)
            except (IndexError, KeyError):
                return fallback

        def _row_flag(name: str, fallback: bool) -> bool:
            """A 0/1 column, tolerant of a row written before it existed."""
            try:
                v = row[name]
            except (IndexError, KeyError):
                return fallback
            if v is None:
                return fallback
            try:
                return bool(int(v))
            except (TypeError, ValueError):
                return fallback

        def _json_list(name: str) -> list:
            try:
                return json.loads(str(row[name] or "[]"))
            except (IndexError, KeyError, ValueError, TypeError):
                return []

        try:
            tag_conditions = json.loads(str(row["tag_conditions_json"] or "[]"))
        except Exception:
            tag_conditions = []
        try:
            recipients = json.loads(str(row["recipients_json"] or "[]"))
        except Exception:
            recipients = []
        return {
            "id": str(row["id"]),
            "tenant_id": str(row["tenant_id"] or "default"),
            "name": str(row["name"] or ""),
            "template_id": str(row["template_id"] or ""),
            "enabled": bool(int(row["enabled"] or 0)),
            "trigger_mode": str(row["trigger_mode"] or "time"),
            "recurrence": str(row["recurrence"] or "daily"),
            "hour": int(row["hour"] or 0),
            "minute": int(row["minute"] or 0),
            "day_of_week": (int(row["day_of_week"]) if row["day_of_week"] is not None else None),
            "day_of_month": (int(row["day_of_month"]) if row["day_of_month"] is not None else None),
            "tag_conditions": tag_conditions,
            "condition_logic": str(row["condition_logic"] or "all"),
            "stop_conditions": _json_list("stop_conditions_json"),
            "destination_rules": _json_list("destination_rules_json"),
            "report_columns": _json_list("report_columns_json"),
            "stop_condition_logic": _row_text("stop_condition_logic", "all"),
            "id_tag": _row_text("id_tag"),
            "file_name_pattern": _row_text("file_name_pattern"),
            "cycle_started_utc": _row_text("cycle_started_utc"),
            "cycle_report_id": _row_text("cycle_report_id"),
            "segment_tag": _row_text("segment_tag"),
            "segment_gateway": _row_text("segment_gateway"),
            "template_ids": _json_list("template_ids_json"),
            "output_path": _row_text("output_path"),
            "start_edge": _row_flag("start_edge", True),
            "cycle_end": _row_text("cycle_end"),
            "start_drop": _row_text("start_drop"),
            "cycle_segments": _json_list("cycle_segments_json"),
            "deliver_email": bool(int(row["deliver_email"] or 0)),
            "recipients": recipients,
            "email_subject": str(row["email_subject"] or ""),
            "email_body": str(row["email_body"] or ""),
            "email_profile_id": str(row["email_profile_id"] or ""),
            "format": str(row["format"] or "pdf"),
            "require_gateway_running": bool(
                int(row["require_gateway_running"] or 0)
                if "require_gateway_running" in row.keys()
                else 0
            ),
            # Attachments: PDF defaults on for existing rows, CSV/TXT off.
            "attach_pdf": bool(
                int(row["attach_pdf"] if "attach_pdf" in row.keys() and row["attach_pdf"] is not None else 1)
            ),
            "attach_csv": bool(
                int(row["attach_csv"] if "attach_csv" in row.keys() and row["attach_csv"] is not None else 0)
            ),
            "attach_txt": bool(
                int(row["attach_txt"] if "attach_txt" in row.keys() and row["attach_txt"] is not None else 0)
            ),
            "created_utc": str(row["created_utc"] or ""),
            "updated_utc": str(row["updated_utc"] or ""),
            "last_run_utc": str(row["last_run_utc"] or "") or None,
            "next_run_utc": str(row["next_run_utc"] or "") or None,
            "last_status": str(row["last_status"] or "") or None,
            "last_error": str(row["last_error"] or "") or None,
        }

    # --- generated reports ---
    def list_generated(
        self,
        tenant_id: str | None = None,
        limit: int = 200,
        schedule_id: str | None = None,
        template_id: str | None = None,
        from_utc: str | None = None,
        to_utc: str | None = None,
        column: str | None = None,
        value: str | None = None,
        schedule_name: str | None = None,
    ) -> list[dict[str, Any]]:
        """2026-11-16: the generated reports ARE the test results - each cycle
        run carries the values read at the time (meta.columns: Part #, Result
        ...). Filters by date, by a column's value (a part number, PASS) and by
        schedule name make "the last 5 tests of part X" and "today's results"
        one read of this table."""
        tid = (tenant_id or get_current_tenant() or "default").strip() or "default"
        lim = max(1, min(int(limit or 200), 2000))
        clauses = ["tenant_id = ?"]
        params: list[Any] = [tid]
        if schedule_id:
            clauses.append("schedule_id = ?")
            params.append(str(schedule_id))
        if template_id:
            clauses.append("template_id = ?")
            params.append(str(template_id))
        f_txt = self._norm_stamp(from_utc)
        t_txt = self._norm_stamp(to_utc)
        if f_txt:
            clauses.append("created_utc >= ?")
            params.append(f_txt)
        if t_txt:
            clauses.append("created_utc <= ?")
            params.append(t_txt)
        if schedule_name:
            clauses.append("LOWER(COALESCE(schedule_name, '')) LIKE ?")
            params.append("%" + str(schedule_name).strip().lower() + "%")
        col = str(column or "").strip()
        if col:
            # meta_json.columns is {label: value}; a label may hold spaces.
            path = '$.columns."%s"' % col.replace('"', "")
            clauses.append("json_extract(meta_json, ?) IS NOT NULL")
            params.append(path)
            if value not in (None, ""):
                clauses.append("LOWER(CAST(json_extract(meta_json, ?) AS TEXT)) LIKE ?")
                params.append(path)
                params.append("%" + str(value).strip().lower() + "%")
        sql = (
            "SELECT * FROM generated_reports WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_utc DESC LIMIT ?"
        )
        params.append(lim)
        with self._connect_read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_generated(r) for r in rows]

    @staticmethod
    def _norm_stamp(value: Any) -> str:
        """'2026-11-16T10:00:00Z' / '2026-11-16 10:00' -> 'YYYY-MM-DD HH:MM:SS' or ''."""
        txt = str(value or "").strip()
        if not txt:
            return ""
        txt = txt.replace("T", " ").replace("Z", "")
        if "+" in txt[10:]:
            txt = txt[: txt.index("+", 10)]
        return (txt + ":00:00")[:19] if len(txt) >= 10 else ""

    def export_generated_table(self, **filters) -> tuple[list[str], list[list[Any]]]:
        """The filtered generated reports as one table: when, template,
        schedule, state, file, and one column per stored result column (the
        union of every row's meta.columns, in first-seen order)."""
        rows = self.list_generated(**filters)
        labels: list[str] = []
        for g in rows:
            for k in ((g.get("meta") or {}).get("columns") or {}).keys():
                if k not in labels:
                    labels.append(str(k))
        header = ["Generated (UTC)", "Template", "Schedule", "State", "File", *labels]
        body: list[list[Any]] = []
        for g in rows:
            cols = (g.get("meta") or {}).get("columns") or {}
            body.append([str(g.get("created_utc") or "")[:19], str(g.get("template_name") or ""),
                         str(g.get("schedule_name") or ""), str(g.get("render_state") or "ready"),
                         str(g.get("file_name") or "")] + [cols.get(k, "") for k in labels])
        return header, body

    def get_generated(self, generated_id: str, tenant_id: str | None = None) -> dict[str, Any] | None:
        tid = (tenant_id or get_current_tenant() or "default").strip() or "default"
        with self._connect_read() as conn:
            row = conn.execute(
                "SELECT * FROM generated_reports WHERE tenant_id = ? AND id = ?",
                (tid, str(generated_id)),
            ).fetchone()
        return self._row_to_generated(row) if row else None

    # ------------------------------------------------------------------ #
    # 2026-11-02: a report exists from the moment its run starts.
    #
    # Asked for directly: "it doesn't matter if the file is created or not,
    # the report metadata should be shown on the generated reports
    # automatically - to show the customer when the report is created, and
    # if generating the PDF failed the user can always preview or regenerate
    # the data of that report, locally or from the web with the cloud's
    # information." Until now the record was written only AFTER the PDF, so
    # a slow or failed render meant the report did not exist anywhere.
    #
    # The row is inserted with meta.render_state = "pending" before the
    # render, carries the DATA snapshot (render_data_json) once the data
    # phase is done, and is updated to "ready" (file fields filled) or
    # "failed" (render_error). Every state change is mirrored to the cloud
    # when a cloud is configured, and never touches it otherwise.
    # ------------------------------------------------------------------ #
    _render_data_column_ready = False

    def _ensure_render_data_column(self, conn: sqlite3.Connection) -> None:
        if self._render_data_column_ready:
            return
        try:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(generated_reports)").fetchall()}
            if "render_data_json" not in cols:
                conn.execute("ALTER TABLE generated_reports ADD COLUMN render_data_json TEXT NULL")
                conn.commit()
        except Exception:
            pass
        self._render_data_column_ready = True

    @staticmethod
    def _cloud_enabled() -> bool:
        """Is there a cloud to mirror into? "If the cloud is not enabled,
        ignore the cloud" - no thread, no resolver, no log line."""
        try:
            from app.state import app_store as _st
            return bool(_st._cloud_sync_possible())        # noqa: SLF001
        except Exception:
            return False

    def _mirror_async(self, full: dict[str, Any]) -> None:
        if not full or not self._cloud_enabled():
            return
        try:
            import threading
            from app.services.reports_cloud_uploader import upload_and_mirror

            def _push(rec: dict[str, Any], store: "ReportsStore") -> None:
                try:
                    storage_path = upload_and_mirror(rec)
                except Exception:
                    storage_path = None
                if storage_path:
                    try:
                        store._set_storage_path(str(rec.get("id") or ""), storage_path)
                    except Exception:
                        pass

            threading.Thread(target=_push, args=(dict(full), self),
                             name="tn-report-mirror", daemon=True).start()
        except Exception:
            pass

    def update_generated_render(
        self,
        generated_id: str,
        *,
        tenant_id: str | None = None,
        render_state: str,
        render_error: str = "",
        render_seconds: float | None = None,
        file_path: str | None = None,
        file_name: str | None = None,
        file_bytes: int | None = None,
        file_sha256: str | None = None,
        render_data: Any = None,
        meta_patch: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Move a generated record to "ready" or "failed" (or back to
        "pending" for a regenerate), filling in whatever is known.

        2026-11-17: also "collecting" -> "pending" for a cycle's record, with
        `meta_patch` completing its window; and "cancelled"."""
        tid = (tenant_id or get_current_tenant() or "default").strip() or "default"
        current = self.get_generated(generated_id, tenant_id=tid)
        if not current:
            return None
        meta = dict(current.get("meta") or {})
        if isinstance(meta_patch, dict):
            meta.update(meta_patch)
        if str(render_state or "") == "pending" and str(meta.get("render_state") or "") != "pending":
            # the hour after which "pending" reads as failed counts from HERE,
            # not from when the row was made: a cycle's record exists from its
            # start, and a two-hour test must not read as failed at its end
            meta["pending_since"] = _now_text_utc()
        meta["render_state"] = str(render_state or "ready")
        if render_error:
            meta["render_error"] = str(render_error)[:500]
        else:
            meta.pop("render_error", None)
        if render_seconds is not None:
            meta["render_seconds"] = round(float(render_seconds), 2)
        sets = ["meta_json = ?"]
        args: list[Any] = [json.dumps(meta, ensure_ascii=False)]
        if file_path is not None:
            sets.append("file_path = ?"); args.append(str(file_path))
        if file_name is not None:
            sets.append("file_name = ?"); args.append(str(file_name))
        if file_bytes is not None:
            sets.append("file_bytes = ?"); args.append(int(file_bytes))
        if file_sha256 is not None:
            sets.append("file_sha256 = ?"); args.append(str(file_sha256) or None)
        snap_text: str | None = None
        if render_data is not None:
            try:
                snap_text = json.dumps(render_data, ensure_ascii=False, default=str)
            except Exception:
                snap_text = None
        with self._write_lock:
            with self._connect() as conn:
                self._ensure_render_data_column(conn)
                if snap_text is not None:
                    sets.append("render_data_json = ?"); args.append(snap_text)
                conn.execute(
                    f"UPDATE generated_reports SET {', '.join(sets)} WHERE tenant_id = ? AND id = ?",
                    (*args, tid, str(generated_id)),
                )
                conn.commit()
        full = self.get_generated(generated_id, tenant_id=tid) or {}
        if full:
            rec = dict(full)
            if snap_text is not None:
                rec["render_data_json"] = snap_text
            self._mirror_async(rec)
        return full

    #: A report that has been "pending" this long was abandoned by a process
    #: that is gone; it is reported as failed so nothing waits on it.
    PENDING_MAX_AGE_S = 3600

    def fail_orphaned_pending(self, reason: str = "") -> int:
        """Mark every report still "pending" as failed. Called at boot.

        2026-11-02, from a customer edge: the backend was restarted while a
        report was being generated. The row stayed "Generating..." forever -
        nothing could finish it - and the page, which refreshes while any
        row is pending, kept refreshing forever. Every state must have a
        way out; this is the way out for a render whose process died.
        """
        why = reason or ("the edge restarted while this report was being generated - "
                         "regenerate it")
        n = 0
        with self._write_lock:
            with self._connect() as conn:
                # 2026-12-08: only the newest rows can be pending - a pending
                # row older than an hour already reads as failed. The LIKE
                # walked every report at boot (34k rows on the dev store).
                rows = conn.execute(
                    "SELECT id, meta_json FROM generated_reports "
                    "WHERE rowid > COALESCE((SELECT MAX(rowid) FROM generated_reports), 0) - 5000 "
                    "AND meta_json LIKE '%\"render_state\": \"pending\"%'").fetchall()
                for r in rows:
                    try:
                        meta = json.loads(str(r["meta_json"] or "{}"))
                    except Exception:
                        meta = {}
                    if str(meta.get("render_state") or "") != "pending":
                        continue
                    meta["render_state"] = "failed"
                    meta["render_error"] = why
                    conn.execute("UPDATE generated_reports SET meta_json = ? WHERE id = ?",
                                 (json.dumps(meta, ensure_ascii=False), str(r["id"])))
                    n += 1
                conn.commit()
        return n

    def get_generated_render_data(self, generated_id: str, tenant_id: str | None = None) -> dict[str, Any] | None:
        tid = (tenant_id or get_current_tenant() or "default").strip() or "default"
        try:
            with self._connect() as conn:
                self._ensure_render_data_column(conn)
                row = conn.execute(
                    "SELECT render_data_json FROM generated_reports WHERE tenant_id = ? AND id = ?",
                    (tid, str(generated_id)),
                ).fetchone()
        except Exception:
            return None
        if not row or not row[0]:
            return None
        try:
            data = json.loads(str(row[0]))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def insert_generated(self, record: dict[str, Any]) -> dict[str, Any]:
        tid = (record.get("tenant_id") or get_current_tenant() or "default").strip() or "default"
        gid = str(record.get("id") or "").strip() or _new_id("rpt")
        now = _utc_now()
        with self._write_lock:
            with self._connect() as conn:
                self._ensure_render_data_column(conn)
                conn.execute(
                    """
                    INSERT INTO generated_reports (
                      id, tenant_id, template_id, template_name,
                      schedule_id, schedule_name, triggered_by,
                      file_path, file_name, file_bytes, file_sha256,
                      created_utc, email_status, email_message, email_recipients_json, meta_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        gid, tid,
                        str(record.get("template_id") or "") or None,
                        str(record.get("template_name") or "") or None,
                        str(record.get("schedule_id") or "") or None,
                        str(record.get("schedule_name") or "") or None,
                        str(record.get("triggered_by") or "manual"),
                        str(record.get("file_path") or ""),
                        str(record.get("file_name") or ""),
                        int(record.get("file_bytes") or 0),
                        str(record.get("file_sha256") or "") or None,
                        str(record.get("created_utc") or now),
                        str(record.get("email_status") or "") or None,
                        str(record.get("email_message") or "") or None,
                        json.dumps(record.get("email_recipients") or [], ensure_ascii=False),
                        json.dumps(record.get("meta") or {}, ensure_ascii=False),
                    ),
                )
                conn.commit()
        full = self.get_generated(gid, tenant_id=tid) or {}
        self._mirror_async(full)
        return full

    def _set_storage_path(self, generated_id: str, storage_path: str) -> None:
        """Backfill the local `storage_path` column after a successful upload.
        Local SQLite stays authoritative even if the cloud copy lags."""
        if not (generated_id and storage_path):
            return
        with self._write_lock:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE generated_reports SET storage_path = ? WHERE id = ?",
                    (storage_path, generated_id),
                )
                conn.commit()

    def update_generated_email_status(
        self,
        generated_id: str,
        status: str,
        message: str | None = None,
        recipients: list[str] | None = None,
    ) -> None:
        with self._write_lock:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE generated_reports SET email_status = ?, email_message = ?, email_recipients_json = ? "
                    "WHERE id = ?",
                    (
                        status,
                        message,
                        json.dumps(recipients or [], ensure_ascii=False),
                        str(generated_id),
                    ),
                )
                conn.commit()

    def delete_generated(self, generated_id: str, tenant_id: str | None = None) -> bool:
        tid = (tenant_id or get_current_tenant() or "default").strip() or "default"
        record = self.get_generated(generated_id, tenant_id=tid)
        if not record:
            return False
        with self._write_lock:
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM generated_reports WHERE tenant_id = ? AND id = ?",
                    (tid, str(generated_id)),
                )
                conn.commit()
        # Best-effort file unlink.
        try:
            path = Path(record.get("file_path") or "")
            if path.exists():
                path.unlink()
        except Exception:
            pass
        return True

    @staticmethod
    def _effective_state(meta: Any, created_utc: str) -> str:
        """pending | ready | failed - and a pending row older than an hour is
        "failed" (reported with its own reason), so no page polls it forever."""
        st = str((meta or {}).get("render_state") or "ready")
        if st != "pending":
            return st
        try:
            from datetime import datetime as _dt, timezone as _tz
            since_txt = str((meta or {}).get("pending_since") or created_utc)
            made = _dt.strptime(since_txt[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=_tz.utc)
            if (_dt.now(_tz.utc) - made).total_seconds() > ReportsStore.PENDING_MAX_AGE_S:
                return "failed-stale"
        except Exception:
            pass
        return "pending"

    @staticmethod
    def _row_to_generated(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if not row:
            return None
        try:
            recipients = json.loads(str(row["email_recipients_json"] or "[]"))
        except Exception:
            recipients = []
        try:
            meta = json.loads(str(row["meta_json"] or "{}"))
        except Exception:
            meta = {}
        # storage_path is a 2026-05-18 addition; older rows lack the column.
        try:
            storage_path = str(row["storage_path"] or "") or None
        except Exception:
            storage_path = None
        _state = ReportsStore._effective_state(meta, str(row["created_utc"] or ""))
        return {
            "id": str(row["id"]),
            "tenant_id": str(row["tenant_id"] or "default"),
            "template_id": str(row["template_id"] or "") or None,
            "template_name": str(row["template_name"] or "") or None,
            "schedule_id": str(row["schedule_id"] or "") or None,
            "schedule_name": str(row["schedule_name"] or "") or None,
            "triggered_by": str(row["triggered_by"] or "manual"),
            "file_path": str(row["file_path"] or ""),
            "file_name": str(row["file_name"] or ""),
            "file_bytes": int(row["file_bytes"] or 0),
            "file_sha256": str(row["file_sha256"] or "") or None,
            "storage_path": storage_path,
            "created_utc": str(row["created_utc"] or ""),
            # A record written before 2026-11-02 has no state: it was only
            # ever written after a successful render, so it is "ready".
            "render_state": _state.replace("failed-stale", "failed"),
            "render_error": (str((meta or {}).get("render_error") or "") or None)
                            if _state != "failed-stale"
                            else "did not finish within an hour - regenerate it",
            "email_status": str(row["email_status"] or "") or None,
            "email_message": str(row["email_message"] or "") or None,
            "email_recipients": recipients,
            "meta": meta,
        }

    # --- migration helper ---
    def migrate_from_bootstrap(self, bootstrap: dict[str, Any], tenant_id: str = "default") -> dict[str, int]:
        """One-shot migration from the legacy `reporting_setup` JSON blob.

        Called by AppStore on startup if any templates/schedules exist in the
        config_documents store but are missing from the dedicated tables.
        Returns counts so the boot path can log what moved.
        """
        moved_templates = 0
        moved_schedules = 0
        reporting = bootstrap.get("reporting_setup") if isinstance(bootstrap, dict) else None
        if not isinstance(reporting, dict):
            return {"templates": 0, "schedules": 0}
        templates = reporting.get("templates") or []
        if isinstance(templates, list):
            for tpl in templates:
                if not isinstance(tpl, dict) or not tpl.get("id"):
                    continue
                if self.get_template(str(tpl.get("id")), tenant_id=tenant_id):
                    continue
                self.upsert_template(
                    {
                        "id": tpl.get("id"),
                        "name": tpl.get("name") or "Imported template",
                        "description": tpl.get("description") or "",
                        "definition": {"sections": [], "filters": tpl.get("filters") or {}},
                    },
                    tenant_id=tenant_id,
                    created_by=str(tpl.get("created_by") or ""),
                )
                moved_templates += 1
        schedules = reporting.get("schedules") or []
        if isinstance(schedules, list):
            for sch in schedules:
                if not isinstance(sch, dict) or not sch.get("id"):
                    continue
                if self.get_schedule(str(sch.get("id")), tenant_id=tenant_id):
                    continue
                self.upsert_schedule(
                    {
                        "id": sch.get("id"),
                        "name": sch.get("name") or "Imported schedule",
                        "template_id": sch.get("template_id") or "",
                        "enabled": bool(sch.get("enabled", True)),
                        "trigger_mode": sch.get("trigger_mode") or "time",
                        "recurrence": sch.get("recurrence") or "daily",
                        "hour": sch.get("hour"),
                        "minute": sch.get("minute"),
                        "day_of_week": sch.get("day_of_week"),
                        "day_of_month": sch.get("day_of_month"),
                        "tag_conditions": sch.get("tag_conditions") or [],
                        "condition_logic": sch.get("condition_logic") or "all",
                        "deliver_email": bool(sch.get("deliver_email", False)),
                        "recipients": sch.get("recipients") or [],
                        "format": sch.get("format") or "pdf",
                    },
                    tenant_id=tenant_id,
                )
                moved_schedules += 1
        return {"templates": moved_templates, "schedules": moved_schedules}


# ---------------------------------------------------------------------------
# Demo templates
# ---------------------------------------------------------------------------
#
# Ship a small set of high-quality report templates so a fresh edge has
# something to show in customer demos without anyone having to assemble
# them by hand. Each template is keyed by a stable `tpl-demo-*` id so
# seed_demo_templates() is idempotent across restarts and won't overwrite
# whatever the customer customises after the fact.
#
# Tag/gateway placeholders use "DEMO_*" identifiers — the Reporting UI
# already shows an editor where the customer maps the demo series to
# their actual tag names; until they do that the chart panels render
# empty but the layout is the visual proof of capability.

def _demo_series(label: str, tag_name: str, color: str, *, axis: str = "left",
                 chart_type: str = "", unit: str = "",
                 multiplier: float = 1, offset: float = 0,
                 gateway_id: str = "") -> dict[str, Any]:
    return {
        "id": _new_id("ser"),
        "label": label,
        "gateway_id": gateway_id or "DEMO_GATEWAY",
        "tag_name": tag_name,
        "color": color,
        "axis": axis,
        "chart_type": chart_type,
        "unit": unit,
        "multiplier": multiplier,
        "offset": offset,
    }


def _build_demo_templates() -> list[dict[str, Any]]:
    teal = "#14a89a"
    teal_dark = "#0e8479"
    amber = "#d39d3a"
    red = "#d35454"
    blue = "#1f78d1"
    purple = "#7c3aed"
    grey = "#6b7280"

    process_batch = {
        "id": "tpl-demo-process-batch",
        "name": "Process Batch Summary",
        "description": "End-to-end record of one production batch — setpoints vs actuals, time-in-spec, deviations.",
        "definition": {
            "sections": [
                {"type": "header", "title": "Process Batch Report", "subtitle": "Batch traceability + quality at a glance"},
                {"type": "text", "text": "This template captures the full lifecycle of a single batch: temperature/pressure trends versus setpoints, KPIs for in-spec time, and a deviation log so QA can audit the run in one page."},
                {"type": "kpi_grid", "title": "Batch KPIs", "columns": 4, "items": [
                    {"label": "Batch duration (min)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_BATCH_DURATION_MIN", "operator": "any", "aggregation": "max"},
                    {"label": "Avg temp (°C)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_PROCESS_TEMP_C", "operator": "any", "aggregation": "avg"},
                    {"label": "Time in spec (%)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_PROCESS_TEMP_C", "operator": "between", "value1": 78, "value2": 82, "aggregation": "percent"},
                    {"label": "Deviations", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_PROCESS_TEMP_C", "operator": "outside", "value1": 78, "value2": 82, "aggregation": "count"},
                ]},
                {"type": "line_chart", "title": "Process temperature vs setpoint", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_PROCESS_TEMP_C", "time_range": {"preset": "8h"}, "readings_count": 480, "series": [
                    _demo_series("Process temp (°C)", "DEMO_PROCESS_TEMP_C", teal),
                    _demo_series("Setpoint (°C)", "DEMO_PROCESS_SETPOINT_C", amber, chart_type="line"),
                ]},
                {"type": "line_chart", "title": "Pressure and flow", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_PROCESS_PRESSURE_BAR", "time_range": {"preset": "8h"}, "readings_count": 480, "series": [
                    _demo_series("Pressure (bar)", "DEMO_PROCESS_PRESSURE_BAR", blue),
                    _demo_series("Flow (L/min)", "DEMO_PROCESS_FLOW_LPM", purple, axis="right"),
                ]},
                {"type": "table_list", "title": "Top deviations during batch", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_PROCESS_TEMP_C", "list_limit": 12, "time_range": {"preset": "8h"}},
            ]
        },
    }

    oee = {
        "id": "tpl-demo-oee",
        "name": "OEE — Availability · Performance · Quality",
        "description": "Classic OEE breakdown with stop-cause Pareto and shift comparison.",
        "definition": {
            "sections": [
                {"type": "header", "title": "OEE Report", "subtitle": "Availability × Performance × Quality"},
                {"type": "text", "text": "Industry-standard OEE view: the three contributing factors, their product, the dominant stop causes, and a shift-by-shift comparison so supervisors can spot the worst-performing window."},
                {"type": "kpi_grid", "title": "OEE breakdown", "columns": 4, "items": [
                    {"label": "OEE (%)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_OEE_TOTAL", "operator": "any", "aggregation": "avg"},
                    {"label": "Availability (%)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_OEE_AVAILABILITY", "operator": "any", "aggregation": "avg"},
                    {"label": "Performance (%)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_OEE_PERFORMANCE", "operator": "any", "aggregation": "avg"},
                    {"label": "Quality (%)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_OEE_QUALITY", "operator": "any", "aggregation": "avg"},
                ]},
                {"type": "bar_chart", "title": "OEE by shift", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_OEE_TOTAL", "time_range": {"preset": "7d"}, "readings_count": 21, "series": [
                    _demo_series("Shift A", "DEMO_OEE_SHIFT_A", teal),
                    _demo_series("Shift B", "DEMO_OEE_SHIFT_B", teal_dark),
                    _demo_series("Shift C", "DEMO_OEE_SHIFT_C", amber),
                ]},
                {"type": "pie_chart", "title": "Downtime by cause (last 7 days)", "data_source_type": "computed", "gateway_id": "DEMO_GATEWAY", "compute_rules": [
                    {"id": "r1", "label": "Mechanical", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_STOP_REASON_CODE", "operator": "eq", "value1": 1, "aggregation": "count", "color": red},
                    {"id": "r2", "label": "Material starvation", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_STOP_REASON_CODE", "operator": "eq", "value1": 2, "aggregation": "count", "color": amber},
                    {"id": "r3", "label": "Changeover", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_STOP_REASON_CODE", "operator": "eq", "value1": 3, "aggregation": "count", "color": blue},
                    {"id": "r4", "label": "Operator", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_STOP_REASON_CODE", "operator": "eq", "value1": 4, "aggregation": "count", "color": purple},
                    {"id": "r5", "label": "Other", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_STOP_REASON_CODE", "operator": "eq", "value1": 5, "aggregation": "count", "color": grey},
                ]},
                {"type": "line_chart", "title": "OEE trend (rolling)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_OEE_TOTAL", "time_range": {"preset": "30d"}, "readings_count": 720, "series": [
                    _demo_series("OEE (%)", "DEMO_OEE_TOTAL", teal),
                    _demo_series("Target (%)", "DEMO_OEE_TARGET", amber),
                ]},
            ]
        },
    }

    energy = {
        "id": "tpl-demo-energy",
        "name": "Energy Consumption Report",
        "description": "Power, energy, peak demand and cost per kWh broken down by line/machine.",
        "definition": {
            "sections": [
                {"type": "header", "title": "Energy Report", "subtitle": "Active power, demand peaks and cost attribution"},
                {"type": "text", "text": "How much energy each line is consuming, when peak demand spikes, and where money is being spent. Pairs naturally with the power-meter gateway."},
                {"type": "kpi_grid", "title": "Energy KPIs (24h)", "columns": 4, "items": [
                    {"label": "Total kWh", "gateway_id": "DEMO_POWER_METER", "tag_name": "DEMO_ENERGY_KWH", "operator": "any", "aggregation": "sum"},
                    {"label": "Peak demand (kW)", "gateway_id": "DEMO_POWER_METER", "tag_name": "DEMO_ACTIVE_POWER_KW", "operator": "any", "aggregation": "max"},
                    {"label": "Avg power factor", "gateway_id": "DEMO_POWER_METER", "tag_name": "DEMO_POWER_FACTOR", "operator": "any", "aggregation": "avg"},
                    {"label": "Cost @ 0.18 €/kWh", "gateway_id": "DEMO_POWER_METER", "tag_name": "DEMO_ENERGY_KWH", "operator": "any", "aggregation": "sum", "multiplier": 0.18},
                ]},
                {"type": "line_chart", "title": "Active power trend (24h)", "gateway_id": "DEMO_POWER_METER", "tag_name": "DEMO_ACTIVE_POWER_KW", "time_range": {"preset": "24h"}, "readings_count": 1440, "series": [
                    _demo_series("Line 1 (kW)", "DEMO_LINE1_POWER_KW", teal),
                    _demo_series("Line 2 (kW)", "DEMO_LINE2_POWER_KW", blue),
                    _demo_series("Compressor (kW)", "DEMO_COMPRESSOR_POWER_KW", purple),
                ]},
                {"type": "bar_chart", "title": "Energy by line (last 7 days, kWh)", "gateway_id": "DEMO_POWER_METER", "tag_name": "DEMO_ENERGY_KWH", "time_range": {"preset": "7d"}, "readings_count": 7, "series": [
                    _demo_series("Line 1", "DEMO_LINE1_ENERGY_KWH", teal),
                    _demo_series("Line 2", "DEMO_LINE2_ENERGY_KWH", blue),
                    _demo_series("Utilities", "DEMO_UTILITIES_ENERGY_KWH", purple),
                ]},
                {"type": "line_chart", "title": "Voltage / current / power factor", "gateway_id": "DEMO_POWER_METER", "tag_name": "DEMO_VOLTAGE_V", "time_range": {"preset": "24h"}, "readings_count": 1440, "series": [
                    _demo_series("Voltage (V)", "DEMO_VOLTAGE_V", teal),
                    _demo_series("Current (A)", "DEMO_CURRENT_A", amber, axis="right"),
                    _demo_series("Power factor", "DEMO_POWER_FACTOR", purple, axis="right"),
                ]},
            ]
        },
    }

    multi_series = {
        "id": "tpl-demo-multi-series",
        "name": "Multi-Series Comparison",
        "description": "Compare any 6 tags on dual axes — temperatures, flows, pressures, vibration, you name it.",
        "definition": {
            "sections": [
                {"type": "header", "title": "Multi-Series Comparison", "subtitle": "Side-by-side overlay of up to six signals"},
                {"type": "text", "text": "When the root cause of a deviation isn't obvious, overlay every plausible signal at the same time-scale. This template ships with six placeholder series on a dual-axis chart you can re-map to your tags in seconds."},
                {"type": "kpi_grid", "title": "Series headlines", "columns": 3, "items": [
                    {"label": "Series 1 avg", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_SIGNAL_A", "operator": "any", "aggregation": "avg"},
                    {"label": "Series 2 avg", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_SIGNAL_B", "operator": "any", "aggregation": "avg"},
                    {"label": "Series 3 avg", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_SIGNAL_C", "operator": "any", "aggregation": "avg"},
                    {"label": "Series 4 avg", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_SIGNAL_D", "operator": "any", "aggregation": "avg"},
                    {"label": "Series 5 avg", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_SIGNAL_E", "operator": "any", "aggregation": "avg"},
                    {"label": "Series 6 avg", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_SIGNAL_F", "operator": "any", "aggregation": "avg"},
                ]},
                {"type": "line_chart", "title": "Dual-axis overlay (24h)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_SIGNAL_A", "time_range": {"preset": "24h"}, "readings_count": 480, "series": [
                    _demo_series("Signal A", "DEMO_SIGNAL_A", teal),
                    _demo_series("Signal B", "DEMO_SIGNAL_B", blue),
                    _demo_series("Signal C", "DEMO_SIGNAL_C", purple),
                    _demo_series("Signal D (right axis)", "DEMO_SIGNAL_D", amber, axis="right"),
                    _demo_series("Signal E (right axis)", "DEMO_SIGNAL_E", red, axis="right"),
                    _demo_series("Signal F (right axis)", "DEMO_SIGNAL_F", grey, axis="right"),
                ]},
                {"type": "table_list", "title": "Most recent values across all series", "gateway_id": "DEMO_GATEWAY", "tag_name": "", "list_limit": 30, "time_range": {"preset": "1h"}},
            ]
        },
    }

    quality = {
        "id": "tpl-demo-quality-yield",
        "name": "Quality & Yield",
        "description": "First-pass yield, reject reasons Pareto, SPC-style limits on the key dimension.",
        "definition": {
            "sections": [
                {"type": "header", "title": "Quality & Yield Report", "subtitle": "First-pass yield, reject drivers, dimensional control"},
                {"type": "text", "text": "What the line produced, how much of it passed first time, and where the rejects came from. Includes an SPC-style chart with upper/lower control limits on the critical dimension."},
                {"type": "kpi_grid", "title": "Quality KPIs", "columns": 4, "items": [
                    {"label": "Units produced", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_UNITS_PRODUCED", "operator": "any", "aggregation": "sum"},
                    {"label": "First-pass yield (%)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_FIRST_PASS_YIELD", "operator": "any", "aggregation": "avg"},
                    {"label": "Scrap (units)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_SCRAP_UNITS", "operator": "any", "aggregation": "sum"},
                    {"label": "Cpk (estimated)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_CPK", "operator": "any", "aggregation": "avg"},
                ]},
                {"type": "pie_chart", "title": "Reject reasons (Pareto)", "data_source_type": "computed", "gateway_id": "DEMO_GATEWAY", "compute_rules": [
                    {"id": "q1", "label": "Dimensional", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_REJECT_CODE", "operator": "eq", "value1": 1, "aggregation": "count", "color": red},
                    {"id": "q2", "label": "Surface defect", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_REJECT_CODE", "operator": "eq", "value1": 2, "aggregation": "count", "color": amber},
                    {"id": "q3", "label": "Weight", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_REJECT_CODE", "operator": "eq", "value1": 3, "aggregation": "count", "color": blue},
                    {"id": "q4", "label": "Label / barcode", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_REJECT_CODE", "operator": "eq", "value1": 4, "aggregation": "count", "color": purple},
                    {"id": "q5", "label": "Other", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_REJECT_CODE", "operator": "eq", "value1": 5, "aggregation": "count", "color": grey},
                ]},
                {"type": "line_chart", "title": "Critical dimension vs UCL/LCL", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_KEY_DIMENSION_MM", "time_range": {"preset": "24h"}, "readings_count": 720, "series": [
                    _demo_series("Measured (mm)", "DEMO_KEY_DIMENSION_MM", teal),
                    _demo_series("Target", "DEMO_KEY_DIMENSION_TARGET_MM", blue),
                    _demo_series("UCL", "DEMO_KEY_DIMENSION_UCL_MM", red, chart_type="line"),
                    _demo_series("LCL", "DEMO_KEY_DIMENSION_LCL_MM", red, chart_type="line"),
                ]},
                {"type": "bar_chart", "title": "Yield by shift (last 7 days)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_FIRST_PASS_YIELD", "time_range": {"preset": "7d"}, "readings_count": 21, "series": [
                    _demo_series("Shift A", "DEMO_YIELD_SHIFT_A", teal),
                    _demo_series("Shift B", "DEMO_YIELD_SHIFT_B", blue),
                    _demo_series("Shift C", "DEMO_YIELD_SHIFT_C", purple),
                ]},
            ]
        },
    }

    downtime = {
        "id": "tpl-demo-downtime-mttr",
        "name": "Downtime & MTTR",
        "description": "Mean-time-between-failure, mean-time-to-repair, top offending assets and a stops timeline.",
        "definition": {
            "sections": [
                {"type": "header", "title": "Downtime & MTTR", "subtitle": "Where the line stops, for how long, and how fast it recovers"},
                {"type": "text", "text": "Reliability-engineering view: MTBF / MTTR per asset, total stop minutes by line, and a timeline showing exactly when each stop happened over the last week. Pairs with the alarm event log."},
                {"type": "kpi_grid", "title": "Reliability KPIs", "columns": 4, "items": [
                    {"label": "Stops (7d)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_LINE_STOP", "operator": "eq", "value1": 1, "aggregation": "count"},
                    {"label": "MTBF (h)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_MTBF_HOURS", "operator": "any", "aggregation": "avg"},
                    {"label": "MTTR (min)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_MTTR_MINUTES", "operator": "any", "aggregation": "avg"},
                    {"label": "Total downtime (min)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_DOWNTIME_MINUTES", "operator": "any", "aggregation": "sum"},
                ]},
                {"type": "bar_chart", "title": "Downtime minutes by asset (7d)", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_DOWNTIME_MINUTES", "time_range": {"preset": "7d"}, "readings_count": 7, "series": [
                    _demo_series("Filler", "DEMO_DOWNTIME_FILLER", red),
                    _demo_series("Capper", "DEMO_DOWNTIME_CAPPER", amber),
                    _demo_series("Labeller", "DEMO_DOWNTIME_LABELLER", blue),
                    _demo_series("Palletiser", "DEMO_DOWNTIME_PALLETISER", purple),
                ]},
                {"type": "line_chart", "title": "Line state timeline", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_LINE_STATE", "time_range": {"preset": "7d"}, "readings_count": 1000, "series": [
                    _demo_series("Line state (0 = down, 1 = up)", "DEMO_LINE_STATE", teal, chart_type="area"),
                ]},
                {"type": "table_list", "title": "Recent stops with duration", "gateway_id": "DEMO_GATEWAY", "tag_name": "DEMO_LINE_STOP", "list_limit": 20, "time_range": {"preset": "7d"}},
            ]
        },
    }

    return [process_batch, oee, energy, multi_series, quality, downtime]
