"""RELEASE GATE — the standard 10-minute validation for committing a new version.

Run this against the RUNNING freshly-built app before committing/tagging a
release. It executes the full-system suite (scripts/validate_full_12h.py) for
10 minutes and exits 0 only on "OVERALL: PASS".

Release flow:
    1. build both installers      cd desktop && npm run dist
                                  (also copies them to every folder listed in
                                   scripts/build_output_paths.txt - edit that
                                   text file to add or move a destination)
    2. install/launch the build   (quit old app first; portable re-extracts)
    3. gate                       python scripts/validate_release.py
    4. on PASS (exit 0)           commit / tag / ship
       on FAIL (exit 2)           read scripts/validation_out/validation_report.txt

Covers: BOOT HEALTH of the last launch (spawn -> /api/health 200 <= 15 s, no
splash "did not respond", backend boot instrumentation present — 2026-08-21),
collection cadence + loss, chart-feed latency, historian freshness,
local DB truth, outbox depth, cloud PG lag, API + AI-module probes,
batch/report/alarm/trigger snapshots, resource trends, and the log census
(stalls, restarts, lock-watchdog starvation dumps).

Before that it runs the source checks, which need no hardware and no running
app, and stops on the first failure rather than spending ten minutes to learn
something a second of grep would have caught. They exist because each guards a
fault that shipped: a hook read before its declaration, a commit call made on
the wrong object, an ifm channel typed wrong, a config document that silently
changed shape, a Start payload that dropped the fields the protocol needs,
an unticked tag that got collected anyway, and a PRAGMA the source asked for
but no connection ever received.
"""
import os
import subprocess
import sys


# 2026-12-08: the configuration tables live in trustnode_config.db beside the
# store; a raw read of the store must attach it (only for the app store).
def _cfg_conn(path, *a, **k):
    import os as _os
    import sqlite3 as _sq
    c = _sq.connect(path, *a, **k)
    p = str(path)
    if p.startswith("file:"):
        p = p[5:].split("?", 1)[0]
    if _os.path.basename(p) == "trustnode_app_store.db":
        try:
            c.execute("ATTACH DATABASE ? AS cfg", (_os.path.join(_os.path.dirname(_os.path.abspath(p)), "trustnode_config.db"),))
        except Exception:
            pass
    return c

HERE = os.path.dirname(os.path.abspath(__file__))
env = dict(os.environ)
env.setdefault("VAL_DURATION_S", "600")
# 2026-11-17: "boot block is from THIS run" is judged against when the RUN
# started. The run is this gate - source checks included, which now take 20
# to 80 minutes - not the full-system stage alone, or an app launched right
# before the gate (as its own message asks) fails by the length of the source
# phase. The stage reads this; set it beforehand to re-run only the stage.
import time as _time
env.setdefault("VAL_RUN_STARTED_AT", str(_time.time()))
env.setdefault("PYTHONIOENCODING", "utf-8")

# 2026-10-20: the login this gate uses to drive the running app used to be
# a literal default inside validate_full_12h.py, so the gate "just worked"
# by carrying a real operator password in the repo. The password now comes
# from the environment or from .env, which is gitignored.
#
# Checked HERE, before anything runs: the credential is not needed until
# the 10-minute full-system stage, and discovering it is missing after ten
# minutes of source checks is its own small cruelty.
# 2026-11-04, from the owner: "the gate should be running to the current
# installation, edge and tenant, using the admin users in place for this
# edge". VAL_USER is read from .env as well (it used to be ignored there and
# default to admin-mari, an account of ANOTHER customer on the dev PC - its
# data was pruned and the gate failed for reasons unrelated to the build).
_dotenv = os.path.join(os.path.dirname(HERE), ".env")
try:
    with open(_dotenv, encoding="utf-8") as _fh:
        for _line in _fh:
            _line = _line.strip()
            if _line.startswith("#") or "=" not in _line:
                continue
            _k, _v = _line.split("=", 1)
            if _k in ("VAL_PASS", "VAL_USER") and not env.get(_k):
                env[_k] = _v.strip().strip("'\"")
except OSError:
    pass
env.setdefault("VAL_USER", "admin")
if False:  # 2026-11-04: no VAL_PASS -> the gate uses a temporary admin of this edge
    print("RELEASE GATE: cannot run - no VAL_PASS.", flush=True)
    print("  The full-system stage signs in to the running app. Put the", flush=True)
    print("  password in .env (gitignored) as  VAL_PASS=...  or set it in", flush=True)
    print("  the environment. VAL_USER (default admin) must be an admin of THIS edge.", flush=True)
    sys.exit(2)

SOURCE_CHECKS = [
    # 2026-10-20: a lazy import naming something that does not exist runs
    # only when its line runs, and an except around it hides the whole
    # feature. That is how the report-template mirror was dead for months.
    ("lazy imports resolve", "test_lazy_imports_resolve.py"),
    ("hook order / TDZ", "test_hook_deps_tdz.py"),
    ("historian commit path", "test_historian_commit_path.py"),
    ("ifm channel typing", "test_ifm_channels_unit.py"),
    ("config document shape", "test_config_fingerprint.py"),
    ("gateway + Start payload", "test_gateway_ui_regressions.py"),
    # 2026-08-28
    ("what gets collected", "test_collect_selection.py"),
    ("sqlite write pragmas", "test_sqlite_write_pragmas.py"),
    ("config read lock-free", "test_config_read_no_write_lock.py"),
    ("config survives DB load", "test_scoped_config_survives_load.py"),
    ("modbus tcp gateway", "test_modbus_tcp_gateway.py"),
    ("device catalogue + CIP params", "test_device_catalogue.py"),
    ("oee dashboard api", "test_oee_dashboard_api.py"),
    ("ui consistency", "audit_ui_consistency.py"),
    ("power chart window", "test_power_series_window.py"),
    # 2026-08-29: a gateway whose every tag reads BAD reported running=True,
    # last_error=None and a climbing write count while the block was physically
    # off the network. Rows are not the same thing as readings.
    ("unreachable device is reported", "test_gateway_all_bad_reports.py"),
    # 2026-08-29: a hard-coded category list hid seventeen OEE widgets from
    # the picker, and a pin that never read must not draw as OFF.
    ("dashboard widget picker", "test_dashboard_widget_picker.py"),
    # 2026-08-30: boot force-stopped the power meter AND persisted
    # enabled=false, so it never came back after a restart and the operator's
    # setting was destroyed doing it.
    ("power survives a restart", "test_power_survives_restart.py"),
    # 2026-08-30: an ifm gateway with tag names but no datapoints started,
    # went green and never read anything.
    ("block gateway is addressable", "test_block_gateway_addressable.py"),
    # 2026-08-30: POINT I/O read without a PLC. SKIPs when no adapter answers,
    # so it is safe on a machine that has none.
    ("point i/o without a plc", "test_point_io_e2e.py"),
    # 2026-08-30: a save from a half-loaded page destroyed a PLC gateway with
    # 49 tags. The blank-write guard never fired - the payload was not blank,
    # just almost empty.
    ("config survives a partial save", "test_config_bulk_removal_guard.py"),
    ("config survives a slow boot", "test_config_survives_boot.py"),
    # 2026-08-30: interpolation was wrapped in `{false ?` by the Configure
    # redesign and never rehomed, so the option vanished from the UI.
    ("chart interpolation + range", "test_chart_options.py"),
    # 2026-08-31: start-up paid for a 17 s historian scan and a 1.66 GB WAL.
    ("start-up cost", "test_boot_startup_cost.py"),
    # 2026-12-06, customer edge: a backend stuck opening a 72 GB store outlived
    # the app that started it, held the database, and no later start got past
    # it. The watch must be armed before the store is opened.
    ("no orphan while opening the store", "test_parent_watch_before_store_open.py"),
    # 2026-12-06, same incident, desktop side: a still-starting backend was
    # reported as failed at 120 s, Retry killed it mid-open, and the crash path
    # and the supervisor each started another one. Drives the BUILT shell with
    # a fake backend, so it needs desktop/dist and no TrustNode running.
    ("desktop start-up scenarios", "test_desktop_boot_scenarios.py"),
    # 2026-08-31: a placeholder "default" tenant matched every legacy scope,
    # so another customer's gateway was served as the operator's own.
    ("scope never crosses customers", "test_scope_no_cross_customer.py"),
    # 2026-08-31: restart must lose nothing, and deleting must be allowed.
    # One rule replaced three intent-guessing guards: you may write what
    # you read (base_version).
    ("restart recovery + versioned writes", "test_restart_recovery.py"),
    # 2026-10-22: the portal runs the CLOUD control-plane store, which
    # re-implements ~21 methods of the SQLite one. upsert_license grew
    # package_key/seats/limits on 2026-08-22; the cloud copy did not, so
    # creating a licence raised TypeError and the portal showed a bare
    # 500. Every SQLite-path test passed throughout.
    ("cloud store matches the sqlite store", "test_cloud_store_signatures.py"),
    # 2026-10-22: getRuntimeSurface() calls every hosted page "cloud", and
    # isReadOnlySession() treated "cloud" as read-only unconditionally - so
    # the DEVELOPER PORTAL refused every edit for a global admin, in the
    # frontend, before any request reached the backend.
    ("portal is writable for an admin", "test_portal_not_readonly.py"),
    # 2026-10-22: the backend is spawned AFTER the splash, so anything that
    # kills the process at the FIRST BrowserWindow presents as "the backend
    # never responded" - and that death is native, so no JS handler fires
    # and nothing is logged. A breadcrumb now makes the next launch fall
    # back to software rendering instead of failing the same way.
    ("app starts without a usable GPU", "test_first_window_safety.py"),
    ("deleted gateway stops; browser parity", "test_worker_and_browser_parity.py"),
    # 2026-08-31: a customer froze after 24 h. Connections were never closed
    # and each held up to 128 MB of page cache; the app now also records
    # its own memory/CPU so the next one is diagnosable from history.
    ("self metrics + connection lifetime", "test_app_self_metrics.py"),
    # 2026-08-31: the shipped exe still said "Electron", GitHub, Inc.
    ("shipped exe branding", "test_exe_branding.py"),
    # 2026-08-31: the export wrote the live buffer (a few hundred rows) or a
    # single 20 000-row page, never the whole range.
    ("historian export is complete", "test_historian_export_complete.py"),
    # 2026-08-31: an EM122 was saved as an EM525 register map and read 0.0
    # from every register while reporting itself healthy. SKIPs with no meter.
    ("power meter commissioning", "test_power_meter_e2e.py"),
    # 2026-08-31: "Today (since midnight)" was frozen at the hour it was
    # chosen, so the window slid and the totals never accumulated.
    ("power period is an anchor", "test_power_period_window.py"),
    # 2026-08-31: OEE > Overview. Stops, Pareto grouping and a previous
    # period had to exist in the service - the page may not compute OEE.
    ("oee overview contract", "test_oee_overview_contract.py"),
    # 2026-08-31: OEE > Machine Detail. Editing one field of a downtime
    # event used to blank the other three, so "add a comment" erased the
    # reason somebody walked to the machine to establish.
    ("oee machine detail contract", "test_oee_machine_detail_contract.py"),
    # 2026-08-31: the Data Export assistant - filters, aggregation, pivot,
    # streaming - in its own router so the historian read path is untouched.
    ("data export assistant", "test_data_export.py"),
    # 2026-08-31: retention deleted 7.1 GB and the 16 GB file never shrank;
    # and nothing ever pruned the cloud copy.
    ("retention reclaims disk + cloud prune", "test_retention_reclaim.py"),
    # 2026-08-30: CSV/TXT exports wrote nothing whenever a gateway filter was
    # set, because the filter compared a field GatewayConfig does not have.
    # 2026-08-31: the OEE Overview shipped with a temporal-dead-zone error
    # that took the whole page down behind the error boundary. This walk opens
    # every page in a real browser and fails on that boundary - it would have
    # caught it. It was not here because it could no longer log in and so
    # reported all sixteen pages as broken; fixed the same day. Brings its own
    # throwaway backend, so it needs no install and no hardware.
    # 2026-09-02: the front end "froze after a few hours" and saves failed
    # with "Token expired". Nothing renewed the session and nothing handled a
    # 401, so every poller failed in silence. Renewal, the 401 retry, the
    # grace window and revocation-survives-refresh are all pinned here.
    # 2026-09-02: a collection trigger added while gateways were RUNNING
    # reached no worker, so the global trigger set stayed empty - and empty
    # means "no gating". The rule was saved, shown, and every reading was
    # written exactly as if it did not exist.
    # 2026-09-02: an ifm master on fieldbus offered bytes 0-1 of a 446-byte
    # assembly and nothing else. The layout below it was derived from the
    # operator's own AL1326 and cross-checked against the same block's IoT
    # Core answers; this pins it to that capture.
    # 2026-09-02: a meter's ticked registers were stored as a LIST of names,
    # which matched no branch of the resolver and was silently replaced by the
    # profile default - so a single-phase EM122 polled the 3-phase map and
    # wrote a permanent 0.0 for two phases that do not exist.
    ("a meter collects what was ticked", "test_meter_register_selection.py"),
    ("ifm fieldbus layout", "test_ifm_fieldbus_layout.py"),
    # 2026-09-02: schedule triggers, and rules scoped to one gateway or to
    # all of them. The gate used to return ONE verdict for the whole site.
    ("schedule triggers + gateway scope", "test_collection_schedule_triggers.py"),
    ("a trigger actually gates writes", "test_collection_trigger_gates_writes.py"),
    ("a session survives a shift", "test_session_survives_a_shift.py"),
    ("every page opens in a browser", "run_ui_smoke.py"),
    ("csv / txt file exports", "test_file_sinks.py"),
    ("file exports: scope, rate, xlsx", "test_file_exports.py"),
    ("csv/txt/excel written for real", "test_export_files_e2e.py"),
    ("historical dashboards freeze", "test_dashboard_historical.py"),
    ("cycle-triggered reports", "test_report_cycle_triggers.py"),
    ("reports on the phone (lite LAN)", "test_lite_reports.py"),
    ("the cloud report mirror binds", "test_cloud_report_mirror.py"),
    ("report segments + per-section windows", "test_report_segments.py"),
    ("a slow start-up retries", "test_startup_reads_retry.py"),
    ("report reads do not wait on the writer", "test_reports_store_reads.py"),
    ("report layout + side-by-side", "test_report_layout.py"),
    ("a TCU test report renders", "smoke_tcu_test_report.py"),
    ("cycle trigger -> report", "smoke_cycle_trigger_report.py"),
    ("the schedule editor can set a cycle", "test_schedule_ui_contract.py"),
    # 2026-10-14: the onboarding chain - customer, licence, edge, activation
    # code, login. Every link has failed in production at least once.
    ("onboarding: licence, activation, login", "test_onboarding_activation_login.py"),
    # 2026-10-20: the line above drives the STORE. This one drives the
    # HTTP endpoint, and while it was in neither the gate nor CI,
    # local-finalize returned 400 on every activation and nobody saw it.
    ("activation leaves a usable admin", "test_activation_creates_admin.py"),
    # 2026-10-22: a new machine activates from the LOGIN screen, with no
    # Authorization header. The edge fetched the licence modules with two
    # upstream GETs forwarding that absent header; both were refused, the
    # failure was swallowed, and the edge held NO entitlements - so every
    # menu showed whatever was ticked on the licence.
    ("activation carries the licence modules", "test_activation_carries_modules.py"),
    # 2026-10-22: isPageLicensed() opens with `if (!required) return true`,
    # so a page missing from MODULE_KEY_BY_PAGE shows on every edge whatever
    # the licence says - three were. And admins skipped the licence gate
    # outright, which is who actually uses a customer edge.
    ("the menu shows only licensed modules", "test_menu_licence_gating.py"),
    # 2026-10-22, from a customer edge: a user whose role is `operator`
    # was told "Database connections could not be saved ... role
    # 'operator' may not PUT /api/app-store/domain" just by opening the
    # page. The backend is right to refuse; seven debounced auto-savers
    # asked anyway, because isReadOnlySession() only knows viewer and
    # client. The guard must read currentUser.role - the api.js cache is
    # filled by its own effect and would skip an ADMIN's save.
    ("config writes follow the role, not read-only", "test_config_write_roles.py"),
    # 2026-10-22: "forgot password is not working" and "the code is not
    # being sent". login_audit held ZERO code requests, ever - the Forgot
    # panel called the PORTAL's tenant-scoped reset while the Supabase
    # code endpoints built two days earlier had no caller at all. And no
    # local user had an email, because the create/edit paths sent the
    # address to the cloud and dropped it locally.
    ("forgot password: code, then set a password", "test_recovery_code_flow.py"),
    # 2026-10-23: reports file themselves into the customer's own folder
    # tree now - rules on a tag value choose the folder and the name. The
    # check with teeth is the one that was ALREADY broken: there was no
    # collision handling at all, so two reports resolving to the same name
    # silently overwrote each other and the earlier PDF was gone.
    ("report destinations never overwrite", "test_report_destinations.py"),
    # 2026-10-23, reported as "app not starting": the splash gave up at
    # 120s. Boot was reading a 7.3 GB database with PRAGMA quick_check to
    # decide whether it could delete safety copies that did not exist -
    # 15.8s of a 15.9s AppStore(), on every boot, growing with history.
    ("boot does not verify a store it will not change", "test_boot_reclaim_cost.py"),
    # 2026-10-22, from a customer install: after activation the locally
    # created users could not log in, and many sites have no internet at
    # all. This drives an ACTIVATED edge with every cloud variable stripped
    # and the cloud URL pointed at a black hole: activation, an admin
    # creating a user, that user logging in, an admin resetting them, and
    # the local recovery path - none of which may need the network.
    ("local users + recovery, fully offline", "test_local_users_offline.py"),
    # 2026-10-22: "Request Code" did nothing on a customer machine.
    # send_code() needs a Supabase URL AND an anon key and read the
    # ENVIRONMENT ONLY - a fresh install has no .env and the activation
    # code never carried a key, so it returned supabase_not_configured
    # while the screen still said a code had been sent.
    ("the cloud can issue a recovery code", "test_recovery_code_config.py"),
    # 2026-10-20: the whole journey in one run - customer+email, licence,
    # edge, code, activation, login, recovery. The per-link tests each
    # build their own starting state, so none of them saw that activation
    # blanked the company contact_email it had just been given.
    ("onboarding flow, end to end", "validate_onboarding_flow.py"),
    # 2026-10-30: a workspace carries what the operator built, never who the
    # machine is. A wiped-and-reactivated edge imported the old machine's
    # workspace and inherited its edge id, its licence receipt and its
    # tenant - then wrote config under a scope it did not read from.
    ("a workspace carries no machine identity", "test_workspace_isolation.py"),
    # 2026-10-30: a side service must never stall collection. current_port()
    # took a non-reentrant lock then called is_running(), which takes it
    # again - the thread deadlocked against itself WHILE HOLDING the lock
    # and the gateway went from 1 s to 8.02 s per cycle, last_error=None.
    ("outbound services cannot stall collection", "test_outbound_never_blocks_collection.py"),
    # 2026-10-30: one report pattern behaved two ways depending on whether
    # the tag value happened to contain a dot, so {Work_Order} was a folder
    # for one work order and a file for the next.
    ("report paths mean the same thing every run", "test_report_paths.py"),
    # 2026-10-30: the Remote Access page warned that no firewall rule
    # allowed the backend while the rule existed and matched. netsh only
    # prints the Program line with `verbose`, so the probe searched output
    # that could not contain the path - and ensure_backend_rule() re-added
    # the rule on every start because of it.
    ("the firewall probe reads the real rule", "test_firewall_rule_probe.py"),
    # 2026-10-30, rule 1b, from a dying remote session: Remote Access read
    # and wrote the LEGACY UNSCOPED table, so in a file holding three edges
    # "the LAN settings" were whichever edge wrote last. And the same edge
    # held two personal documents - `|cust-a|` and `|-|` - because
    # _build_scope_key degrades to `-` when the identity read comes back
    # short, and canonicalisation could not heal a split once both had rows.
    ("LAN settings belong to this edge", "test_lan_settings_scope.py"),
    # 2026-10-30, the operator locked out of their own edge over the LAN:
    # every users_access save wrote the document's hash straight over the
    # AuthStore row, so a document carrying a stale or foreign hash silently
    # replaced a password that worked - and the boot migration fed EVERY
    # edge's users_access in the file into this edge's login store.
    ("a save cannot invalidate a working password", "test_password_not_clobbered.py"),
    # The same rule against the ARTIFACT, because the source being right has
    # never been evidence of what shipped. This one earned its place: the
    # first fix passed every source check and still clobbered the password
    # in the packaged build.
    ("the shipped build keeps the password too", "test_packaged_password_safety.py"),
    # 2026-10-30: editing a SAVED schedule raised sqlite3.ProgrammingError
    # (35 bindings wanted, 34 supplied) because report_columns_json was added
    # to the UPDATE's SET list without a value. Creating one worked, so only a
    # customer with a saved schedule ever hit it - and the destination they
    # were setting never saved, so reports kept landing in the old folder.
    ("a saved schedule can be edited again", "test_reports_schedule_roundtrip.py"),
    # 2026-10-30, measured with py-spy: 37 threads, four of them for modules
    # this edge is not licensed for, four with no name at all. The gates fail
    # OPEN - an unreadable licence starts the feature rather than silently
    # taking it away.
    ("the edge starts only what it is licensed for", "test_edge_starts_light.py"),
    # 2026-10-31: nine rows on the Diagnostics page and seven said "desktop
    # app", which is why the process burning 74.6% of a core could not be
    # named. Electron tags every child it spawns on the command line.
    ("every process says what it is for", "test_diagnostics_roles.py"),
    # 2026-10-31, THE root cause behind a day of "the edge did not answer in
    # time": get_historian_agg_rows did a pure READ on the WRITER connection,
    # whose timeout is 10s. On an edge collecting at 500 ms it queued behind
    # the historian writer - measured at 12-14s per call, seven inside six
    # seconds - and everything else timed out behind it. Invisible on an idle
    # store, which is why it only ever showed at a customer.
    ("chart reads do not queue behind the writer", "test_historian_reads_dont_queue.py"),
    # 2026-11-02: break-glass admin/admin returned role=admin on a customer's
    # edge, shadowing their own `admin`. A real account always wins.
    ("break-glass never shadows a customer's admin", "test_master_never_shadows_customer.py"),
    # 2026-11-02, from the owner: `default` is the developer tenant; no
    # customer install may file users or data there. Loopback used to mean
    # `default` - measured: historian rows and a cp_users admin under it on
    # an activated edge. Users whose row still says `default` must keep
    # signing in.
    ("an activated edge never writes under `default`", "test_edge_tenant_is_never_default.py"),
    # 2026-11-02: charts read historian_agg_* (never written) and rollups
    # only ran with a deletion policy (no customer has one) - so every wide
    # chart bucketed raw on every refresh, 2.2 s a call, ~10 s with seven
    # widgets, and over a tunnel the edge looked dead.
    ("charts read rollups that exist without a policy", "test_rollups_feed_charts.py"),
    # 2026-11-02: a 4-6 page customer report took 5-10 minutes. KPIs and
    # pies aggregated raw rows on the writer handle, an empty cell scanned
    # the whole historian unscoped, app_settings was re-read 200x per render
    # under the global lock, chart tags were LIKE-matched, and ReportLab got
    # one shape per segment. Customer-shaped store: 7.0 s -> 0.8 s.
    ("the report data phase is instant", "test_report_data_phase_instant.py"),
    # 2026-11-02, asked for: the report exists the moment its run starts -
    # pending, then ready or failed with the reason - with its data stored
    # for preview and regenerate, mirrored only when a cloud is configured.
    ("a generated report exists before its PDF", "test_report_record_first.py"),
    # 2026-11-02, from a customer's PDF: a chart drew below its plot (values
    # under y_min were mapped, never clipped) and every section said its
    # trigger did not fire because the tag was typed in another case.
    ("charts stay in their box and tag case cannot hide data", "test_chart_clip_and_tag_case.py"),
    # 2026-11-02, asked: "aggregate every 2 seconds with the average" for a
    # 2-3 hour test. The section bucket used to be applied AFTER a fetch
    # capped at 5 000 rows that switched to minutes past two hours; the
    # dashboard had no aggregation at all.
    ("a chart aggregates every N seconds, end to end", "test_chart_bucket_seconds.py"),
    # 2026-11-02, from a customer edge the evening the minute rollup tick
    # shipped: collection stalled ("no fresh sample in 90 s"), every API call
    # timed out, a report stuck on "Generating...". The first rollup pass
    # over months of 1 Hz history held the write lock chunk after chunk and
    # nothing yielded - invisible on a small store. Measured: persist p50
    # 0.15 s -> 1.35 s, max 5 s, on only 3 days of data.
    ("the rollup yields to collection", "test_rollup_yields_to_collection.py"),
    # 2026-11-02 review of the fix above: the first pass is bounded to a week,
    # and the rollup/live merge read live only the TAIL - a chart over an
    # older window started a week late. The head is read live too.
    ("a window older than the rollup keeps its head", "test_rollup_floor_keeps_old_data.py"),
    # 2026-11-03, from a customer edge: every config save "Timed out after
    # 20s" for six domains every 10-20 s, gateway 0/1, "reconnecting". One
    # held SQLite write lock + one global store lock = reads and writes all
    # queued 10 s each. Reads never wait for a writer now; a page-driven
    # write answers inside the page's window or is refused with the reason.
    ("a busy store writer never makes the edge look dead", "test_store_busy_never_hangs.py"),
    ("a failed configuration save backs off", "test_failed_save_backs_off.py"),
    ("the installer never copies a multi-GB store", "test_install_copy_is_bounded.py"),
    # 2026-11-03 architecture review: the cycle awaited its own store write
    # (2.86 s stall measured with a 3 s outside hold), the rollup's busy
    # signal watched a queue the write never used, a rollup chunk held the
    # write lock across its read, the idle forwarder wrote 5x/s, and twenty
    # write routes had no bound. Each is a few lines; these keep them.
    ("the collection cycle never waits for the store", "test_collection_never_waits_on_store.py"),
    ("background writers yield", "test_background_writers_yield.py"),
    # 2026-11-03, asked for directly: the Reports module never fails to load
    # and nobody waits on a page. One overview read on a read-only handle,
    # a cached page that renders at once, refresh on the stream's change
    # event, writes refused with a 503 instead of hanging, triggers reading
    # the latest-value cache, and one request gate for every background read.
    ("the Reports module never fails to load", "test_reports_pages_never_wait.py"),
    ("the Reports pages open with content, no page starves another", "test_reports_ui_never_waits.py"),
    ("other pages open with content; the census never counts the historian", "test_pages_open_with_content.py"),
    # 2026-11-04, five things reported: a fitted pill wrapped (zero slack), a
    # preview blocked its request, a time window drew the newest N rows, the
    # trigger window read a key the rows do not carry, and destination rules
    # (which do work end to end - the test proves it through the scheduler).
    ("the five things reported on 2026-11-04", "test_report_fixes_2026_11_04.py"),
    # 2026-11-04: accounts created before the tenant fix carry `default` and
    # saw none of the edge's reports, on the desktop and over LAN.
    ("an account filed under default sees this edge", "test_default_account_sees_edge.py"),
    # 2026-11-04: a permission ticked on the Users page must open its pages -
    # the page rule never read the catalogue (Scheduled Reports checked
    # "Users and access"; OEE, batch and power configuration were dead keys).
    ("a ticked permission opens exactly its pages", "test_permissions_open_pages.py"),
    # 2026-11-04: a 3-series chart on "Last 6 hours" drew 30 seconds - the
    # extra series fetched the newest raw rows and the merge kept the newest N.
    ("every chart series shows the chosen window", "test_dashboard_charts_follow_window.py"),
    # 2026-11-16: the chart was handed a null between every pair of bucketed
    # points - nothing could be drawn; trigger began at the first live row.
    ("a dashboard chart draws its window", "test_dashboard_charts_draw_window.mjs"),
    # 2026-11-16: aggregation did not re-fetch (5 min bars stayed 1 min), no
    # 2 s / custom, blank ends, 130 ms per live tick at 5 000 points,
    # per-bound Y axis, card resized on type change.
    ("aggregation matrix: every type, period and mode; speed; Y bounds", "test_dashboard_aggregation_matrix.mjs"),
    # 2026-11-16, the two customers (parts tested one by one; TCU cycles):
    # PLC-stopped batches evaluated, v2 batch widgets, Data Export pivot,
    # table text + masks, text part ids, KPI menus, Excel wide/text; short
    # cycles and a gated stop; results across runs (filters, CSV/Excel,
    # past-runs section, results table widget, X labels from a tag).
    ("the part-test and TCU paths", "test_part_test_paths.py"),
    ("short cycles never merge; a gated stop is seen", "test_short_cycles_and_gated_stop.py"),
    ("test results across runs", "test_results_across_runs.py"),
    # 2026-11-16: the data filter (other tags' values at the same time) on
    # the four readers, the routes, Data Export and the in-memory evaluator.
    ("data filter", "test_data_filter.py"),
    ("number fields typeable", "test_number_fields_typeable.py"),
    # 2026-11-17: report sections respect their window - raw is raw, charts
    # placed by time, tables joined by time - and the three chart tests that
    # had counted Line shapes (drawn as PolyLines since 2026-11-02) measure
    # the drawn chart again.
    ("report chart window", "test_report_chart_window.py"),
    ("report chart axes", "test_report_chart_axes.py"),
    ("report chart controls", "test_report_chart_controls.py"),
    ("report chart interpolation", "test_report_chart_interpolation.py"),
    # 2026-11-17: every start / stop trigger shape (held, pulse, one tag,
    # stale stop, start dropping first), the Collecting record, discard.
    ("trigger modes", "test_trigger_modes.py"),
    # 2026-11-16: report actions queued behind polls; Regenerate lost the
    # name/folder; Duplicate schedule; each Y-axis bound Auto/Manual/Tag.
    ("generated-report actions answer at once", "test_reports_actions_2026_11_16.py"),
    ("each report Y-axis bound is auto, manual or a tag", "test_report_axis_bounds.py"),
    # 2026-11-16, the owner: an update never adds templates to a customer and
    # never changes one (4 automatic writers found, one overwrote edits).
    ("an update never touches a customer's templates", "test_update_never_touches_templates.py"),
    # 2026-11-16: gateways on one PLC evicted each other; the PLC CSV writers
    # ignored "one row per timestamp"; One-Time was used up by other
    # evaluations and held by the export interval; restarts dropped exports.
    ("gateways on one PLC run independently; CSV keeps its shape", "test_csv_gateways_independent.py"),
    # 2026-11-10: a work order on a STRING tag printed "76668.000" - the
    # collector stores numeric-looking text as a number too.
    ("a string tag prints as its text in reports", "test_string_tag_prints_text.py"),
    # 2026-10-30, asked for directly: "every new installer can be installed
    # in existing computer with all fixes and updates". Boots the PACKAGED
    # backend on a copy of a real workspace with NO data-dir override - the
    # override is what made the last upgrade break slip through, because it
    # meant the default path resolution a customer actually uses was never
    # exercised. Skips cleanly when there is no build or no workspace.
    ("a new build upgrades an existing install", "test_upgrade_over_existing.py"),
    # 2026-10-30: a chart that restarts its X axis when a test starts. The
    # feature existed, in a legacy editor nobody opens - "present in the
    # bundle" was verified and reachability never was.
    ("chart trigger window, and it is reachable", "test_chart_trigger_window.mjs"),
    # 2026-10-30: a drop must move the widget, not rewrite the board.
    ("dashboard layout survives a drop", "test_dashboard_layout.mjs"),
    # 2026-12-07, one report from a customer edge, five surfaces. Each of
    # these fails on the code as it was:
    #   - the Database Overview showed a size that was not the file's;
    #   - a retention policy "did not save" (refusals shown behind the editor,
    #     a full-detail-only policy pruned nothing) and no installation had a
    #     policy unless someone made one;
    #   - the Diagnostics page waited for the stores before showing the CPU;
    #   - a report template could not be duplicated;
    #   - an array of UDTs, and an array inside a UDT, offered no members.
    ("database overview shows the real file sizes", "test_db_overview_real_size.py"),
    ("a retention policy saves, applies and has a default", "test_retention_policy_page.py"),
    ("diagnostics answers while the stores are slow", "test_diagnostics_never_waits.py"),
    ("a report template duplicates in full", "test_report_template_duplicate.mjs"),
    ("AB discovery offers UDT and array members", "test_ab_tag_expansion.py"),
    # 2026-12-07, the same customer edge, that evening. A controller answered
    # the worker with an EMPTY tag table and the app turned that into 236
    # pycomm3 tracebacks a second and a reconnect (full symbol upload) a
    # second; the Database Overview and Backup & Retention pages walked a
    # 95M-row historian on every poll, with no single-flight.
    ("an AB fault is said by name, once, and the worker backs off", "test_ab_fault_path.py"),
    ("the store inspector never walks a big table", "test_inspector_never_counts_big_tables.py"),
    # 2026-12-07, caught by this gate's own 10-minute stage: the telemetry
    # prune scanned the 2.4 GB telemetry file per chunk inside a write
    # transaction and the collection cycle waited 10 s behind it - four
    # holes of 5-11 s in collection while retention ran.
    ("the telemetry prune never blocks the collector", "test_telemetry_prune_never_blocks_collector.py"),
    # 2026-12-08, the same customer, next morning: program tags vanished from
    # discovery (members ate the budget); "Compact" timed out and the staged
    # snapshot replaced a live database at the next start; triggers knew
    # neither == nor text values.
    ("collection triggers: == <> text, per gateway", "test_collection_trigger_operators.py"),
    ("compaction never loses a row and runs at a start", "test_compaction_never_loses_data.py"),
    ("a gateway paused by a trigger is alive", "test_paused_gateway_is_alive.py"),
    # 2026-12-08, from the owner: configuration in its own file, existing
    # installations split at the next start, nothing lost, nothing shadowed.
    ("configuration lives in its own file", "test_config_store_split.py"),
    ("the portal master can always be recovered", "test_master_recovery_flow.py"),
    ("the portal is Supabase-only; an edge's cloud needs a database and a licence", "test_portal_supabase_only.py"),
    ("a slow gateway's live rows reach the dashboard", "test_dashboard_merge_keeps_slow_gateway.mjs"),
    ("a dashboard profile is one batch; the trigger start reads only what it needs", "test_dashboard_batch_and_trigger.py"),
    ("a profile switch is light and a chart never flicks", "test_dashboard_profile_switch_light.mjs"),
    ("the live chart keeps its picture (jsdom)", "test_dashboard_charts_live_light.mjs"),
    ("report trends have no gaps unless asked to break where collection stopped", "test_report_chart_no_false_gaps.py"),
    ("whole-minute aggregate buckets from the rollup equal the raw grouping", "test_agg_bucket_rollup_exact.py"),
    ("a trigger chart finds the same run from the changes-only read as from raw", "test_trigger_changes_only.py"),
    ("dashboard widget title, text style, divider, text card and fine grid options", "test_dashboard_widget_style_options.mjs"),
    ("the login screen does not poll; Diagnostics refreshes on request", "test_login_screen_quiet.py"),
    # 2026-10-20 storage work: the archive that let 7.8 GB of legacy files
    # go without losing the 10.6M readings only they still held; the four
    # retention dials that were declared and read by nothing; and the
    # admin purge, whose tenant scoping is all that protects one customer
    # from deleting another on the shared cloud database.
    ("legacy stores fold, nothing lost", "test_legacy_archive.py"),
    ("every retention dial prunes", "test_retention_prunes_everything.py"),
    ("admin purge is scoped and gated", "test_admin_purge.py"),
    # 2026-10-20: LAN Lite showed "no samples" while the full app on the
    # same machine charted live data - /api/lite-local/live returned two
    # different row shapes depending on which source answered.
    ("Lite live rows carry the right names", "test_lite_live_contract.py"),
    # and the cloud grew to 116 GB because the policy cloud block was
    # normalised and read by nothing.
    ("cloud retention is gated and scoped", "test_cloud_retention_gate.py"),
    # 2026-10-14: a NEW customer's machine has no portal address, nothing in
    # localStorage and an empty local store. The shipped bundle is the only
    # thing that knows where to send the code.
    ("fresh install can activate", "test_fresh_install_activation.py"),
    # 2026-10-17: compaction deleted its own staged result every tick, so the
    # store never shrank, the engine ran continuously and collection starved.
    ("compaction keeps its result", "test_retention_compaction_loop.py"),
    # 2026-10-17: Lite collapsed 4 Y axes to 2 and ignored every unit key, so
    # a dashboard profile rendered differently in the web client view.
    ("lite chart axes match the edge", "test_lite_chart_axes.py"),
    # 2026-10-17: "fit to content" left colWidths unset and trusted ReportLab
    # to size the column - it stretches a Paragraph cell to the full page
    # instead, so every pill stayed page-wide and could only sit on the left.
    # The header band read neither the width nor the position key at all.
    ("a pill fits its text and can be placed", "test_report_pill_width.py"),
    # 2026-10-17: the Data Export window was typed as local wall time and
    # sent in a field called from_utc. On a UTC+1 machine the live store
    # answered 0 rows for a window that held 27,234.
    ("the export window is UTC", "test_export_window_utc.py"),
    # 2026-10-20 (SECURITY): password-reset/public/issue took no credentials
    # and returned the reset token in its own response body - account
    # takeover in two requests, on a route reachable from the internet.
    ("public reset leaks no token", "test_public_reset_no_token_leak.py"),
    # 2026-10-20: sign in and recover with an emailed code, and change a
    # password from the user menu. The code endpoints must stay PUBLIC -
    # behind the auth gate they are unreachable by the only people who need
    # them, which is how the first version shipped.
    ("sign-in and recovery by code", "test_login_codes.py"),
    # 2026-10-17: "Clear All Alarms" only emptied React state. alarms_setup is
    # a protected collection, so the save was refused server-side (12 times
    # since 2026-08-26) and the catch block said nothing - the 300 stored
    # alarms came back on every restart.
    ("a cleared alarm list stays cleared", "test_alarm_clear_persists.py"),
    # 2026-10-17: nothing has ever linted backend/static/lite_view - no build
    # reads it - so an identifier declared in one function and used from
    # another ships. buildManualY was doing exactly that, and the tag monitor
    # threw before it drew anything.
    ("lite view has no undefined names", "test_lite_view_undef.py"),
]

# --------------------------------------------------------------- containment
# Every check starts its own backend, and a check that exits early never gets
# to terminate it. Six orphaned `python -m app` processes survived a sweep on
# 2026-08-31, and the checks that collect for 15-30 s then assert cadence
# failed against the CPU those orphans were using - a different pair each run,
# which is how a flaky gate teaches people to ignore it.
#
# A Job Object with KILL_ON_JOB_CLOSE kills whatever the check spawned when
# the check ends, however it ends. Falls back to a plain call on non-Windows
# or if the job cannot be created.
def _run_contained(argv, run_env=None):
    run_env = run_env or env
    if os.name != "nt":
        return subprocess.call(argv, env=run_env, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
    import ctypes
    from ctypes import wintypes

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [("ReadOperationCount", ctypes.c_ulonglong),
                    ("WriteOperationCount", ctypes.c_ulonglong),
                    ("OtherOperationCount", ctypes.c_ulonglong),
                    ("ReadTransferCount", ctypes.c_ulonglong),
                    ("WriteTransferCount", ctypes.c_ulonglong),
                    ("OtherTransferCount", ctypes.c_ulonglong)]

    class BASIC_LIMIT(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.POINTER(ctypes.c_ulong)),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BASIC_LIMIT),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    JobObjectExtendedLimitInformation = 9
    k32 = ctypes.windll.kernel32
    job = k32.CreateJobObjectW(None, None)
    if job:
        info = EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        k32.SetInformationJobObject(job, JobObjectExtendedLimitInformation,
                                    ctypes.byref(info), ctypes.sizeof(info))
    proc = subprocess.Popen(argv, env=run_env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    if job:
        # Assigned immediately after spawn: `python -m app` takes seconds to
        # import anything, so nothing has escaped in between.
        k32.AssignProcessToJobObject(job, int(proc._handle))
    try:
        return proc.wait()
    finally:
        if job:
            k32.CloseHandle(job)      # KILL_ON_JOB_CLOSE reaps the stragglers


# 2026-11-16: the source checks take over an hour now, so a full-system stage
# that fails only its "boot block is from THIS run" rule (the app was
# relaunched during the source phase) used to cost another hour to re-run.
# VAL_SKIP_SOURCE=1 re-runs ONLY the full-system stage - for that case, right
# after the source checks have passed on the same tree, never instead of them.
_skip_source = str(os.environ.get("VAL_SKIP_SOURCE", "")).strip() in ("1", "true", "yes")
if _skip_source:
    print("RELEASE GATE: source checks SKIPPED (VAL_SKIP_SOURCE=1) - valid only right after a pass of them on this tree", flush=True)
print("RELEASE GATE: source checks...", flush=True)
for label, script in ([] if _skip_source else SOURCE_CHECKS):
    # 2026-10-30: the frontend checks are node, not python. They were run by
    # hand and therefore not run - the dashboard layout one had been broken
    # by an extensionless import for days without anybody noticing.
    _exe = "node" if script.endswith(".mjs") else sys.executable
    # 2026-12-11: every check builds its throwaway stores in %TEMP% and most
    # never remove them - 2,584 folders, 37.5 GB, on the dev machine, whose
    # C: drive reached 0.2 GB free under a 6 h soak (the app's own store is on
    # C:). Each check now gets a TEMP of its own, removed when it ends (after
    # its job object has ended every process that could hold a file there).
    import shutil as _shutil
    import tempfile as _tempfile
    _check_tmp = _tempfile.mkdtemp(prefix="tn-gate-check-")
    _check_env = dict(env, TEMP=_check_tmp, TMP=_check_tmp, TMPDIR=_check_tmp)
    try:
        rc = _run_contained([_exe, os.path.join(HERE, script)], _check_env)
    finally:
        _shutil.rmtree(_check_tmp, ignore_errors=True)
    print("  {0:26s}: {1}".format(label, "PASS" if rc == 0 else "FAIL"), flush=True)
    if rc != 0:
        print("RELEASE GATE: FAIL - do NOT commit. Run "
              "`{1} scripts/{0}` for the detail.".format(
                  script, "node" if script.endswith(".mjs") else "python"), flush=True)
        sys.exit(2)


_TEMP_ADMIN = {"db": "", "user": ""}


def _create_temp_admin(auth_db: str, tenant: str):
    """(username, password) of a new admin in `tenant`, or None.

    Uses the app's own user store (auth_store imports only the standard
    library, so the app is not loaded and nothing else is migrated) and the
    app's pbkdf2 format, so it is a real account the login accepts.
    """
    import atexit
    import base64
    import hashlib
    import secrets
    sys.path.insert(0, os.path.join(os.path.dirname(HERE), "backend"))
    try:
        from app.services.auth_store import AuthStore
    except Exception as exc:                                  # noqa: BLE001
        print("  cannot load the user store: %s" % exc, flush=True)
        return None
    user = "gate-admin-" + secrets.token_hex(3)
    pw = secrets.token_urlsafe(18)
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, 120_000)
    b64 = lambda raw: base64.urlsafe_b64encode(raw).decode("utf-8").rstrip("=")  # noqa: E731
    try:
        store = AuthStore(auth_db)
        store.upsert_user(username=user, password_hash="pbkdf2_sha256$120000$%s$%s" % (b64(salt), b64(digest)),
                          role="admin", tenant_id=tenant, status="active")
    except Exception as exc:                                  # noqa: BLE001
        print("  could not create the temporary admin: %s" % exc, flush=True)
        return None
    _TEMP_ADMIN.update(db=auth_db, user=user)
    atexit.register(_remove_temp_admin)
    return user, pw


def _remove_temp_admin() -> None:
    if not _TEMP_ADMIN.get("user"):
        return
    try:
        from app.services.auth_store import AuthStore
        gone = AuthStore(_TEMP_ADMIN["db"]).delete_user(_TEMP_ADMIN["user"])
        print("RELEASE GATE: temporary admin %r %s" % (
            _TEMP_ADMIN["user"], "removed" if gone else "was already gone"), flush=True)
    except Exception as exc:                                  # noqa: BLE001
        print("RELEASE GATE: could not remove the temporary admin %r: %s - delete it on "
              "Users & Access" % (_TEMP_ADMIN["user"], exc), flush=True)
    _TEMP_ADMIN["user"] = ""


def _edge_account_preflight() -> str:
    """'' when VAL_USER is an admin of the edge under test, else why not.

    The edge's activated tenant is read from the running app's own store,
    read-only (the path comes from /api/health -> workspace.db_path), the
    same rule the backend applies. The account must sign in, be an admin
    and carry that tenant - otherwise every data check reads another
    customer's (or the developer tenant's) data and measures nothing.
    """
    import base64
    import json as _json
    import sqlite3
    import urllib.request
    api = env.get("API") or "http://127.0.0.1:8000"
    try:
        with urllib.request.urlopen(api + "/api/health", timeout=10) as r:
            health = _json.loads(r.read() or b"{}")
    except Exception as exc:                                  # noqa: BLE001
        return "the app is not running at %s (%s) - launch it first" % (api, exc)
    db_path = str(((health.get("workspace") or {}).get("db_path")) or "")
    edge_tenant = ""
    try:
        con = _cfg_conn("file:%s?mode=ro" % db_path.replace("\\", "/"), uri=True, timeout=3)
        row = con.execute("SELECT payload_json FROM config_documents WHERE domain='app_settings' LIMIT 1").fetchone()
        con.close()
        settings = _json.loads(row[0]) if row else {}
        edge_tenant = str(settings.get("tenant_login_realm") or settings.get("tenant_id") or "").strip()
    except Exception as exc:                                  # noqa: BLE001
        return "could not read this edge's tenant from %s (%s)" % (db_path, exc)
    # The account is the ADMIN OF THIS EDGE, looked up in this installation's
    # own user store (read-only). VAL_USER only chooses between several.
    admins = []
    try:
        auth_db = os.path.join(os.path.dirname(db_path), "trustnode_auth.db")
        acon = _cfg_conn("file:%s?mode=ro" % auth_db.replace("\\", "/"), uri=True, timeout=3)
        admins = [str(r[0]) for r in acon.execute(
            "SELECT username FROM users WHERE tenant_id = ? AND LOWER(role) IN ('admin','super') "
            "ORDER BY username", (edge_tenant,)).fetchall()]
        acon.close()
    except Exception as exc:                                  # noqa: BLE001
        return "could not read this edge's users (%s)" % exc
    if not admins:
        return "this edge (tenant %s) has no admin account to test with" % edge_tenant
    wanted = str(env.get("VAL_USER") or "")
    env["VAL_USER"] = wanted if wanted in admins else admins[0]
    if wanted and wanted not in admins:
        print("  VAL_USER %r is not an admin of this edge - using %r" % (wanted, env["VAL_USER"]), flush=True)
    def _login(user, pw):
        body = _json.dumps({"username": user, "password": pw}).encode()
        req = urllib.request.Request(api + "/api/auth/login", data=body,
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return (_json.loads(r.read() or b"{}") or {}).get("token") or ""
        except Exception:                                     # noqa: BLE001
            return ""
    # The .env password is tried only when .env names THIS edge's admin: a
    # password that belongs to another account would only add a failed
    # sign-in against the real admin on every run (and lockouts count them).
    tok = (_login(env["VAL_USER"], env.get("VAL_PASS", ""))
           if env.get("VAL_PASS") and wanted in admins else "")
    if not tok:
        # 2026-11-04, from the owner: "use the password set for the admin
        # user or create admin with access when running the tests". When
        # this edge's admin password is not available, the gate adds a
        # temporary admin to THIS edge's tenant (random password, hashed
        # the way the app hashes) and removes it when the gate ends.
        made = _create_temp_admin(auth_db, edge_tenant)
        if not made:
            return ("VAL_USER %r could not sign in and a temporary admin could not be created"
                    % env["VAL_USER"])
        env["VAL_USER"], env["VAL_PASS"] = made
        print("  %r has no usable password here - testing as the temporary admin %r "
              "(removed when the gate ends)" % (admins[0] if wanted not in admins else wanted, made[0]), flush=True)
        tok = _login(*made)
        if not tok:
            return "the temporary admin %r could not sign in" % made[0]
    try:
        claims = _json.loads(base64.urlsafe_b64decode(tok.split(".")[1] + "=="))
    except Exception:                                         # noqa: BLE001
        return "the login returned no usable token"
    role = str(claims.get("role") or "").lower()
    tenant = str(claims.get("tenant_id") or "").strip()
    print("  gate account: %s  role=%s  tenant=%s  | this edge: tenant=%s  store=%s"
          % (env["VAL_USER"], role, tenant or "-", edge_tenant or "-", db_path), flush=True)
    if role not in ("admin", "super"):
        return "VAL_USER %r is a %r, not an admin" % (env["VAL_USER"], role)
    if edge_tenant and edge_tenant != "default" and tenant not in (edge_tenant, "default", ""):
        return ("VAL_USER %r belongs to tenant %s, but this edge is %s - set VAL_USER/VAL_PASS "
                "in .env to an admin of THIS edge" % (env["VAL_USER"], tenant, edge_tenant))
    return ""


_why = _edge_account_preflight()
if _why:
    print("RELEASE GATE: cannot run - %s." % _why, flush=True)
    sys.exit(2)
print("RELEASE GATE: running the 10-minute full-system validation...", flush=True)
try:
    rc = subprocess.call([sys.executable, os.path.join(HERE, "validate_full_12h.py")], env=env)
finally:
    _remove_temp_admin()
print(f"\nRELEASE GATE: {'PASS - safe to commit this version' if rc == 0 else 'FAIL - do NOT commit; see scripts/validation_out/validation_report.txt'}",
      flush=True)
sys.exit(rc)
