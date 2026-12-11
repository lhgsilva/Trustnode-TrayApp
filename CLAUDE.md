# Working rules for TrustNode Edge

These apply to every request in this repository. They exist because each one
comes from a real incident, not from style preference.

## 0. Read this before planning any change — 2026-10-28

This section is first on purpose. It is the safeguard to apply BEFORE
planning a fix, an improvement or a feature, and it comes from a day where
each of these was violated in turn.

**The main edge app is the source of everything and has to be at 100%.**
Collecting the data, storing it, and printing it into reports, dashboards,
screens and charts is the product. A LAN surface, a cloud mirror, a portal
or a new feature is worth nothing if the edge itself is not completely
reliable. When a change could trade edge reliability for anything else, it
does not ship.

**Do not break what is working while fixing something else.** Before
changing a shared path, say plainly what else runs through it. A fix that
repairs one surface and costs the main app three points of delivery is a
regression, not a fix — that exact trade happened on 2026-10-27, when the
LAN listeners were given the collection loop's thread budget and WebSocket
delivery fell from 97.0% to 93.5%.

**Find the real problem. Do not guess.** Measure before theorising, and
when a theory is wrong, say so and discard it. On 2026-10-27 the slow boot
was blamed on the WAL (boot was unchanged with the WAL at zero) and then
on a `journal_size_limit` that its own test disproved; the actual cause was
`PRAGMA quick_check` reading 7.3 GB to decide whether to delete files that
did not exist. The measurement found it in one run after a day of plausible
guesses.

**Prefer the easy solution.** No new abstraction, layer, option or
mechanism unless the simple version has been tried and failed. Check
whether the mechanism already exists before writing one — a second
firewall helper was written on 2026-10-27 before noticing that
`windows_firewall.py` already did the job, and a duplicate would have
drifted from the installer's rule.

**Never let a validation run against an app somebody is using.** The
release gate is a 10-minute full-system load test. Run against the
operator's live install it produces exactly the symptoms it is meant to
detect — "Devices could not be saved", "Timed out after 60s" — and wastes
everyone's time chasing a fault that is the measurement itself. Ask before
starting it, or run it when the machine is free.

## 1. Never point at old, legacy or wrong data

Before reporting what the app "is doing", confirm you are reading the store the
app is actually using. Getting this wrong produces confident, false answers.

- Check `/api/health` -> `workspace` and `historian_read_routing` first.
- Config lives in `config_documents_scoped` (keyed `tenant|customer|edge`).
  `config_documents` is the legacy unscoped table and is usually stale.
- Not every `.db` under `~/.trustnode_edge/data` is live. `trustnode_edge.db`
  can be months out of date while the running meter data is elsewhere.
- The same applies to code: do not cite or revive a legacy path, a duplicate
  component or a dead endpoint. If two versions exist, establish which one
  ships before touching either.

If you cannot establish which source is live, say so rather than guessing.

## 1b. Scope is not optional — never let one scope read another

The whole app is scope-defined. Configuration belongs to a
`tenant | customer | edge` (and, for personal settings, a user). One SQLite
file routinely holds documents for SEVERAL customers and edges — a
re-activated install has both — so "read the row for this domain" is never a
safe instruction on its own.

- Site-level config is saved under `tenant|customer|edge` (missing customer is
  the literal `-`). Personal domains add `|username`.
- Build that key with `shared_edge_scope_key()` (no request needed) or
  `_build_scope_key(request, domain=...)`. Do NOT re-derive it by hand: a
  second copy of the rule treated a missing customer as "no scope" and read
  the wrong document.
- A background thread reads a domain with
  `app_store.get_domain_scoped_fast(domain)`. It reads THIS edge's scope only.
- **When the edge has an identity, never fall back to the unscoped document.**
  `config_documents` is shared across every scope in the file; serving it as
  "this edge's config" leaks another customer's setup into this one. A miss
  goes through `get_bootstrap_scoped`, whose candidate list is deliberate and
  bounded.
- Only an edge with NO identity may read/write unscoped, because that is where
  its saves go too.

A cross-scope read is a data-protection failure, not a display bug. If you
cannot resolve the scope, return "unknown" and say so — never substitute
another scope's data.

## 2. Do not touch code that is validated and working

Change the smallest surface that fixes the problem.

- No drive-by refactors, renames or "while I'm here" cleanups.
- No reformatting of files you are not fixing.
- If the fix genuinely requires editing a validated, working path, stop and say
  so, with the reason, before making the change.

## 3. Keep it simple and direct

Prefer the plain solution. No new abstraction, layer or configuration switch
unless the simpler version has been tried and failed. Simple code is what makes
rule 2 possible.

## 4. Plan first, then confirm

Before editing code, configuration or schema: state the plan and its
implications, and wait for approval.

Read-only work needs no approval — investigating, reading files and databases,
running tests, and answering questions. Do that freely, then bring the plan.

## 5. Standing constraints

- **Do not lose data.** When in doubt, keep the reading.
- **The release gate must PASS on the running new build before any commit:**
  `python scripts/validate_release.py`. Not on source alone, not on an older
  build.
- **Never browse the live install with headless automation.** A headless UI
  check blanked three live dashboard widgets on 2026-08-22. Read the API or the
  database instead.
- **Never write to the live workspace from a build or a test.** Importing
  `app.state` migrates whatever database the environment points at.
- A test that cannot fail proves nothing. When you add a guard for a bug,
  reintroduce the bug and confirm the guard catches it.

## 6. The cloud surfaces (portal, Lite, Supabase) — 2026-10-13

These come from a day spent finding out why the portal and Lite "stopped
working". Every one of them cost hours because the symptom pointed somewhere
other than the cause.

### Authentication and authorisation are different stores

A login needs BOTH and they fail independently:

- **Supabase Auth** holds the password. `master@trustnode.local` was never
  lost — it was confirmed, unbanned, and `updated_at` equalled its last
  sign-in, which proves the password had not changed. "Restoring" it would
  have *changed* the thing we were trying to preserve.
- **`cp_users`** holds the role and tenant. That row was missing, which is
  what broke the portal.

`_is_global_admin()` is `role=admin AND tenant_id=="default"` — so the
developer view needs a `default` row in **`cp_tenants`** too. It did not
exist, and `cp_users` has a foreign key onto it: the developer scope itself
had never been created when the control plane moved to the cloud.

**Never leave `cp_users.password_hash` blank.** `_verify_password` ends in
`hmac.compare_digest(password, raw)`, so an empty hash authenticates an
EMPTY password. Use a pbkdf2 hash of random bytes you discard.

### "Failed to fetch" is a network error, not a wrong password

A wrong password returns a clean 400. `Failed to fetch` means the browser got
no response at all. Check, in this order: the bundle's target URL, then the
browser/network.

The actual cause on 2026-09-30: `build_lite_cloud_bundle.py` turned the LAN
fork into the cloud app by swapping ONE importmap entry and nothing else, so
the real Supabase client ran against the LAN placeholder `local://lan`. The
correct `config.json` sat on the VPS with nothing reading it — and the
deployed page's fetch targets never listed it, which was visible from outside
the whole time.

- A build that converts one app into another must **assert the result**, not
  trust the replace. Three guards now fail that build.
- **Bump `CACHE_VERSION` in `sw.js` whenever `index.html` changes.** The shell
  is served cache-first; a new page under an old version reaches nobody.
- Make errors name the host and the build, or a stale cached shell and a
  blocked network look identical in a screenshot.

### Mirrors: metadata first, file in parallel

`upload_and_mirror` returned early when there was no `file_path`, so a
storage failure lost the **metadata too** — the report did not exist in the
cloud at all. Metadata is authoritative: write it unconditionally, upload the
bytes alongside, attach `storage_path` after. `ON CONFLICT` must COALESCE
`storage_path` so the metadata-first write cannot null an existing one.

- Record the **run window** in `meta`. It was `{}`, so a mirrored report said
  which template ran but not over what period — regenerating would silently
  use the template's default range.
- `file_bytes` is the file SIZE (an integer). The content only ever lives in
  the Storage bucket.
- A backfill that skips "when the cloud already has rows" skips exactly when
  there is a backlog worth fixing. Retry the *missing* work, capped per run.

### Deploying

- The canonical deploy is the **GitHub Action on push to `main`**; it builds
  the frontend and ships backend + UI together. `vps_deploy.py --apply` pulls
  and restarts the BACKEND ONLY.
- **Ship the backend and the bundle as a pair.** `dist_cloud_readonly` is a
  committed artefact and goes stale: pushing it unrebuilt regresses the portal
  to whenever it was last built.
- The deploy's health probe runs ~2 s after restart and will report
  `HEALTH_FAILED` before uvicorn is listening. Re-check before believing it.
- A traceback in the log at restart is usually the OLD process shutting down.
  Compare its PID against `MainPID`.
- Verify a build by **artifact timestamps**, never by exit code.
- Many rapid SSH sessions trip fail2ban. Batch remote commands into one
  connection.

### Reading the live system

- Ask for environment **key names**, not values — `systemctl show -p
  Environment` prints secrets into the transcript.
- `/api/health` on the cloud is the HOST's licence, not the selected
  customer's. Per-customer modules come from `cp_licenses` ->
  `cp_license_modules`, and those carry PRODUCT keys (`reporting`,
  `historian`), not the `view.lan_*` spelling.
- A git pathspec is relative to the current directory. From a subdirectory, a
  repo-root path silently matches nothing — and a check that matches nothing
  passes.

## 7. Activation codes — the chain, and why they fail

`scripts/test_onboarding_activation_login.py` asserts all of this. Run it
before shipping anything that touches onboarding.

### The chain, in order

A code cannot be issued unless every link exists and is joined up:

```
tenant -> customer -> licence (active, linked to that customer)
                   -> edge    (linked to that customer)
                   -> code    (carries tenant + customer + edge + licence
                               + the infrastructure endpoints)
```

`issue_activation_code` refuses with a specific reason, and each one is a
real mistake someone has made:

| Reason | What it means |
|---|---|
| `customer_id_required` / `edge_id_required` / `license_id_required` | the portal sent an incomplete form |
| `customer_not_found` / `edge_not_found` | created in a different tenant |
| `edge_not_linked_to_customer` | the edge belongs to someone else — this is how an edge ends up reporting into the wrong customer |
| `license_not_linked_to_customer` | the licence belongs to someone else |
| `license_not_active` | suspended/expired: a lapsed customer must not activate new edges |

### The rules that keep it working

- **Issue under the CUSTOMER's tenant, never the issuer's.** The endpoint
  forces this (`_customer_tenant_id(payload.customer_id)`) regardless of what
  the portal sent. Issuing under the master's `default` puts the edge in the
  wrong scope, and everything it writes afterwards lands there.
- **The code carries the endpoints.** `metadata.infrastructure` is resolved
  (per-tenant over global) at issue time, so a brand-new computer learns
  where the portal lives from the code itself. Nobody types a URL. If you
  re-host, update Portal → Infrastructure *first*, then issue new codes.
- **Be liberal in what you accept.** A pasted code survives surrounding
  whitespace, inner spaces, tabs, CRLF, line wrapping, and hyphens that a
  mail client has typographed into en/em dashes. A wrong code still fails —
  tolerance must never become acceptance.
- **TTL has a 5-minute floor.** A shorter one expires before the operator
  finishes typing.
- **Re-applying a used code is idempotent** — a re-install must not be
  blocked by its own previous activation. It returns the edge the code was
  *issued for* and ignores the `edge_id` presented, so one code can never
  license a second machine.
- **`revoked` and `expired` are refused.** Expiry is also written back on
  first sight, so a stale code stops looking valid.

### Before blaming the code

Activation failures are almost never the code itself. Check, in order:

1. Which **tenant** did it get issued under? (`cp_edge_activation_codes.tenant_id`)
2. Does the **customer/edge/licence** triple actually exist in that tenant?
3. Is the licence **active**?
4. Does `metadata.infrastructure.cloud_api_url` point at the portal the edge
   can actually reach?
5. Only then: is the code `issued`, `used`, `revoked` or `expired`?

### Passwords, while you are in there

**Never write a blank `cp_users.password_hash`.** `_verify_password` now
rejects an empty stored hash outright, but the reason matters: its fallback
is `hmac.compare_digest(password, raw)`, and `compare_digest("", "")` is
`True` — a blank hash authenticated a blank password. `upsert_user` always
hashes, so the exposure is any row written **directly** (a migration, a
repair script, a hand-made developer row). Use a pbkdf2 hash of random bytes
you discard when the password lives elsewhere, e.g. in Supabase Auth.

### Activating a customer who has NOT installed anything yet

This is the case that breaks, because on a brand-new machine there is:

- no `cloud_url` in `app_settings` — that is written **by** activation;
- nothing in `localStorage` — it has never talked to a portal;
- an empty local control-plane store — it has never seen this code;
- and the operator is on `http://127.0.0.1`, so the request's own origin is
  useless as a fallback.

**The activation code cannot carry the address.** It is
`secrets.token_urlsafe(24)` — opaque. The endpoints live in the code's
database ROW, readable only by asking the portal the machine does not yet
know how to reach.

So the address comes from the **shipped bundle**, and activation tries, in
this order (`frontend/src/api.js`):

```
[ explicitCloud , storedCloud , CONTROL_PLANE_FALLBACK_URL ]
  Portal address  what worked    DEFAULT_CONTROL_PLANE_URL
  field           last time      (or VITE_TRUSTNODE_CONTROL_PLANE_URL)
```

Rules that keep a new customer able to come online:

- **Never ship a bundle with no portal address.** On 2026-08-25 that list
  came out EMPTY, the loop never ran, and the operator saw a bare
  "activation failed" with no clue. `test_fresh_install_activation.py` now
  checks the BUILT bundles, not just the source — source being right is not
  evidence of what shipped.
- **The operator's Portal address field wins over everything.** A stale
  stored portal must never overrule someone who has typed the right one.
- **An empty candidate list must say so, and name the field to fill in.**
- **The backend never invents a host.** On localhost with nothing configured
  `_resolve_cloud_control_plane_base` returns `""` by design — guessing would
  send a customer's activation to someone else's deployment. The local
  edge-link endpoint forwards upstream when its own store has never seen the
  code, which is always true on a fresh machine.
- Self-hosting: set `VITE_TRUSTNODE_CONTROL_PLANE_URL` at build time so the
  installer ships pointing at the right portal.

## 8. Two traps that make working code look broken — 2026-10-17

Both of these cost a day each because the code read correctly. Neither was a
crash, and neither logged anything.

### A name can hide a timezone bug

`<input type="datetime-local">` returns LOCAL wall time with no zone
(`2026-10-17T17:08:40`). The Data Export page wrote that straight into a
field called `from_utc`, which the service compares against the historian's
`ts_utc`. On a UTC+1 machine every query asked about an hour that had not
happened yet, so Preview and Export were both empty — the correct answer to
the wrong question. Measured on the live store: the typed window returned
**0 rows**, the same window shifted −1 h returned **27,234**.

- An input shows the clock on the wall. Convert at the API boundary, once,
  and run every path through that one conversion — Preview and the two export
  routes were three separate calls.
- When a field is named `*_utc`, check what actually reaches it. The name is
  what stops you looking.

### ReportLab does not shrink a Paragraph to its text

"Fit to content" for a report pill was implemented by leaving `colWidths`
unset and trusting the Table to size itself. For a cell holding a
`Paragraph` it does the opposite: measured, a 140 pt string in a
`colWidths=None` table wrapped to **510.2 pt** — the whole text block. So the
pill was page-wide either way and `hAlign` had nothing left to move, which
is exactly how it was reported: "it is only working for left".

- A content fit has to be measured with `stringWidth`, at the size the cell
  actually prints — a header pill prints at `font_size * 1.35`, and measuring
  it at `font_size` makes the heading wrap.
- Cap the measured width at the page width, or a long pill runs off it.

### And: two controls on one key look like a broken control

The pill's position and the layout card's "Text alignment" both wrote
`section.align`, while the pill-card editor offered a position but no width
at all. Nothing could move, and the control that could not work was the one
the operator kept pressing. A pill's own placement now lives on `pill_align`
(`align` is still read, so saved templates do not shift) and `pill_fit` is
offered everywhere a pill is.

### A protected collection refuses a legitimate clear, silently

`_PROTECTED_COLLECTIONS` in `routers/app_store.py` refuses to replace a saved
collection with an empty list. It exists because a headless check once blanked
three dashboard widgets. But some of those collections are things an operator
is *allowed* to empty — `alarms_setup` is an event log — and "Clear All
Alarms" only emptied React state, so the save that followed said nothing about
intent and was refused. The frontend's `catch (_) {}` swallowed the refusal:

```
app_logs: "Refused to clear 300 saved item(s) in 'alarms_setup': the request
           carried an empty list."
  12 of them, 2026-08-26 -> 2026-10-17, nobody saw one
```

- A clear must carry the operator's intent to the request: an `*IntentRef` set
  by the button, read by the save, forwarded as `allowEmpty`, and only ever
  for an EMPTY payload. `dashboard_configurations` has done this since
  2026-08-31 — copy that shape rather than inventing a second one.
- **Never swallow a failed config save.** A guard that refuses correctly and a
  save that never happened look identical on screen.
- Checking this is one query: `SELECT ... FROM app_logs WHERE message LIKE
  '%Refused to clear%'` tells you whether a guard is eating someone's work.

### `npm run build -- --flag` goes to the LAST command in the chain

`frontend`'s `build` script is a chain (`vite build && npm run lint:undef &&
npm run smoke`). npm appends forwarded arguments to the end of the whole
string, so `build-web-cloud-readonly.ps1`'s
`npm run build -- --outDir dist_cloud_readonly` handed the flags to
`npm run smoke`. vite built with its DEFAULT output and overwrote
`frontend\dist` — the bundle the desktop app ships — with a cloud-configured
one, while `dist_cloud_readonly` was never written. The script then copied
whatever stale bundle was left from an earlier run and printed "Cloud web
bundle created". Exit code 0 the whole way.

- Invoke the tool directly (`npm exec -- vite build ...`) when you need to pass
  it flags. Never forward through a chained script.
- **A build step must assert its own output exists and is newer than the run.**
  Without that check, a mis-targeted build is indistinguishable from a
  successful one — and the stale copy ships.
- A placeholder default (`https://api.example.com`) plus a WARNING at the end
  of a fifteen-minute build is not a safeguard. Default to the documented
  address.

## 9. `default` is the developer tenant — no customer edge may use it — 2026-11-02

From the owner: "`default` is where we have our development users to
control the licences in the portal. None of customer or new installations
should have a default-tenant user. Every new installation is always linked
to a tenant customer id from the portal — customer, edge, licence,
activation." Different customers may reuse the same usernames (`admin`
above all); the tenant is what keeps them apart, so a shared name must
never block a login and never grant anyone another tenant's rights.

What was actually happening, measured on a live activated edge:

```
historian_readings.tenant_id : default, tenant-cust-11e164d2, ...
cp_users                     : (default, admin), (tenant-cust-11e164d2, admin)
```

- **Loopback meant `default`.** The desktop app always arrives from
  127.0.0.1, and `_resolve_from_host` maps that to `default`. Every request
  that ran before a token existed — the login itself, the Users page's save
  — ran as the developer tenant. Now `tenant.effective_tenant()` resolves a
  request with no tenant of its own to the tenant the edge was ACTIVATED
  into (`app_store._configured_tenant_id()`, cached 15 s in `main.py`).
  The strict token-vs-host 403 keys on the HOST alone.
- **2026-11-04, the owner tightened this:** "the developer tenant should
  never be linked to a local edge customer" - and admin accounts are NOT
  moved. One rule decides every session on an activated edge
  (`tenant.edge_session_decision`, applied wherever a token is minted and
  in the request middleware): this edge's accounts as they are; a NON-admin
  `default` row runs as the edge and is moved into it at boot; an ADMIN
  `default` row (a developer account) and another customer's account are
  REFUSED with the reason; the local recovery login runs as the edge.
  Content seeded under `default` before activation moves into the edge at
  boot in small batches (`AppStore.rehome_default_content`; cp_* tables are
  the portal's and are left alone). `test_default_account_sees_edge.py`.
- **`ControlPlaneStore._seed_defaults` inserted `cp_users (default, admin,
  hash("admin"))` into every store** — every customer edge included — and
  the login's any-tenant fallback accepted it. `admin/admin` opened any
  customer's edge as an admin of the developer tenant. A store never seeds
  a credential; the row is removed at boot while it still has the default
  password, and `_cp_row_usable_here` refuses a `default`-tenant
  control-plane row on an activated edge (the portal, which is not
  activated, keeps using it).
- **The users_access mirror homed new users under `default`** because the
  Users page never sends a tenant. `migrate_from_app_store_payload` takes
  `default_tenant` from the caller; an existing account keeps its tenant.
- **Break-glass sat before the real account.** A real account always wins;
  `admin/admin` answers only on an edge with no usable account of that name.

`test_edge_tenant_is_never_default.py` and
`test_master_never_shadows_customer.py` assert all of it, over HTTP on
loopback.

### And the chart path, same day

Charts read `historian_agg_*`, which only the retired legacy retention path
ever wrote (0 rows on every edge measured). The engine writes
`historian_rollup` — but only inside a pass with an active DELETION policy,
which no customer has. So every wide chart bucketed raw on each refresh:
2.2 s a call for 24 h on a 514k-row store, ~10 s with seven widgets, and
over a tunnel "the edge did not answer in time". Rollups now run with or
without a policy (nothing is deleted) and `get_historian_agg_rows` reads
`historian_rollup`, bucketing raw only for the tail the rollup has not
reached. `test_rollups_feed_charts.py`.

## 10. The report engine — why a 6-page report took ten minutes — 2026-11-02

Measured on a customer-shaped store (2.07M rows, 24 tags at 1 Hz, collection
writing every 500 ms), a 4–6 page template with four 3-series charts, eight
KPIs, a pie and two telemetry tables: **7.0 s → 0.8 s**. At the real customer
(8.5M rows/day, more days, slower disk) the same code took 5–10 minutes.
None of it was "the PDF is big". Each cause scaled with the historian or with
collection load, which is why it never showed on a bench:

- **KPIs and pies aggregated raw rows for the whole window on the WRITER
  connection** (10 s timeout, queued behind collection) — 0.28 s per cell
  here, seconds at the customer. Now `_rollup_window_stats()` takes whole
  minutes from `historian_rollup` (exact: n/sum/min/max) and reads only the
  two edges raw, on `_connect_readonly()`.
- **An empty cell retried UNSCOPED** — no tenant, no usable index, a
  `SCAN historian_readings` per cell, and a cross-scope read. On an edge
  with an identity the retry is gone (`_current_tenant_id() == "default"`
  gates it in the three readers).
- **`_get_app_settings()` was called 200× per render**, each a SELECT under
  the global `app_store._lock` on the writer handle. Cached 5 s, dropped on
  save; `_prefer_cloud_reads` goes through it.
- **Chart tags were matched with `LIKE '%tag%'`** — the tag index unused,
  every bucket of the window scanned per series. Exact first; the substring
  match only when the exact name has no rows.
- **ReportLab drew one `Line` shape per segment** (28 000 shapes, 360 000
  attribute validations). One `PolyLine` per series, and a draw cap of 1 500
  points a reader cannot see.
- **The logo was re-encoded and hashed on every page.** One PDF form per logo.
- Rollups now tick every 60 s (`ROLLUP_TICK_S`), so the raw tail is a minute.

**A generated report exists from the moment its run starts.** Asked for
directly: the row is inserted first (`meta.render_state = "pending"`), the
section DATA is stored with it (`render_data_json`), and it becomes `ready`
(file filled in) or `failed` (reason kept) — never absent. The list shows the
state, previews the data without the PDF, and can regenerate the PDF for the
same window. **The cloud is touched only when `_cloud_sync_possible()`** —
then every state change is mirrored and the data snapshot rides along as a
sidecar. `test_report_data_phase_instant.py`, `test_report_record_first.py`.

## 11. A background job must never own the write lock — 2026-11-02, evening

The rollup tick shipped at 17:35 and by the evening a customer edge showed
"Gateway not collecting — no fresh sample in 90 s", every API call "did not
answer in time", and a report stuck on "Generating…". The gate had passed
twice that day. Cause: the engine's FIRST pass over the customer's months of
1 Hz history ran chunk after chunk under `BEGIN IMMEDIATE`, the engine's
`writer_busy_fn` hook had never been wired (so `_writer_busy()` was always
False), and each minute's tick allowed 55 s of that. On the 544k-row dev
store the whole backfill takes seconds, so nothing here could show it.

Measured on 3 days of 1 Hz data with a live writer: persist p50 0.15 s →
**1.35 s, max 5.0 s, six of nine writes over a second**. After the fix:
max 0.25 s, p50 0.011 s. The rules now in `retention_engine.py`:
`ROLLUP_WORK_PER_TICK_S` (3 s of chunk work per tick), a pause after every
chunk at least as long as the chunk held the lock, the collection persist
queue as the writer-busy signal (`state._collection_writer_busy`), and
without a policy a first pass over the last week only
(`NO_POLICY_BACKFILL_S`). `test_rollup_yields_to_collection.py`.

The lesson for rule 0: **a change that scales with the size of the store
has not been tested until it has run against a store the size of a
customer's, with the writer running.** The gate's 10 minutes on this
machine prove delivery here; they prove nothing about a backfill that
takes hours there. Build the big store (`%TEMP%	n_backfill`, `tn_big`,
`tn_cust` scripts in the session scratchpad) and measure the writer's
persist time under the change before shipping it.

### Same evening, the second half: the page was flooding itself

The customer's Diagnostics page showed the gateway storing every second and
the backend at 36% of a core — but the desktop **window** at 72% and the
Logs full of "did not answer in time" with **no server-side `Slow request`
line at all**. Requests were expiring in the browser, never reaching the
edge. `refresh()` on the Reports page fires four requests and had no
in-flight guard; a new effect called it every 3 s while any row was
"pending"; and a row left pending by a backend restart mid-render had no
way out — so the page refreshed four endpoints every 3 s, forever, into six
sockets with 12 s timeouts.

- A report pending when the process is gone is marked failed at boot
  (`fail_orphaned_pending`), and a pending row older than an hour reads as
  failed. Every state needs a way out.
- The page runs one refresh at a time; the pending poll is ONE request,
  every 5 s, for ten minutes at most.
- **Read the Diagnostics page before the theory.** "Stored 1 s ago" and
  "no slow request logged" ruled out the backend in one look; the UI
  process CPU pointed at the page. The screenshot of the banner alone had
  everyone looking at the wrong process for a day.

## 12. One held lock makes the whole edge look dead — 2026-11-03

From a customer edge: every configuration save "Timed out after 20s", six
domains, every 10–20 s; gateway 0/1; "reconnecting"; reads 3.5–5 s. The
customer's log could not even say which build was running (the installer
always says 0.1.0 — boot now prints `[trustnode][boot] build: ...`).

Reproduced with ONE outside connection holding SQLite's write lock
(`scripts/test_store_busy_never_hangs.py`): the store's reads and writes
all went through one Python lock, and a write held it while waiting up to
10 s for SQLite. Six saves queued behind it answered at 10, 20, 30, 40, 50,
60 s; the live view waited behind the historian writer's lock; the log
write on the way OUT of each failed request waited another 10+ s; and the
page re-sent every failed save on every status tick. Nothing was broken —
everything was waiting on everything else.

- **A read never takes a writer's lock.** In WAL a reader never waits for a
  writer; the Python lock was the only thing making it wait. Polled reads
  (live, logs, bootstrap, inspector, config domain, cloud target) run on
  `_connect_readonly()` with no lock; the in-memory latest-rows cache has
  its own lock, not the historian writer's.
- **A page-driven write answers inside the page's window.** The route waits
  6 s for the lock and 4 s for SQLite, then refuses with a 503 that names
  `[trustnode][lock-watchdog]` (`_bounded_store_write` in
  `routers/app_store.py`). A refusal changes nothing; a write that lands
  AFTER the page gave up is what produced the 409 loop.
- **A log line never queues behind a wedged writer** (2 s, then dropped and
  said so on stdout). It ran on the way out of every slow request.
- **A failed UI save backs off** (`SAVE_RETRY_BACKOFF_MS`): the same payload
  is not re-sent for a minute; a changed one goes at once.
- **The installer never copies a multi-GB store** as "insurance"
  (`PRE_UPDATE_COPY_MAX_BYTES`). It copied 8 GB before the splash and left
  it on the disk.

What still has to come from the customer when this recurs: the lines
tagged `[trustnode][lock-watchdog]` in
`%APPDATA%	rustnode-edge-desktopackend.log` name the thread HOLDING
the lock. Everything above bounds the damage; only that log names the cause.

### Same day, the architecture review: one file, many writers

Everything lives in `trustnode_app_store.db`: the collection writer (one
commit per gateway cycle), the rollup (3 s of chunks a minute), the cloud
forwarder (bursts of 2000 rows), config saves, logs, reports, control
plane. SQLite has ONE writer, and its busy wait is a sleep-poll lottery,
not a queue — under contention one waiter can lose every retry. The rules
that keep the collector first:

- **The collector never waits for the store.** The cycle hands its rows to
  the gateway's persist pool and carries on (`_schedule_historian_write`);
  one flush per gateway at a time, later cycles go into the FIFO buffer and
  the running flush drains them in order. Measured before: a 3 s outside
  hold stalled the cycle 2.86 s.
- **Background writers yield to it, and the signal must be real.**
  `_collection_writer_busy` asks `plc_manager.historian_write_pending()`;
  the earlier queue check was on a pool the write never used, so the hook
  was still always False with it "wired".
- **A background writer reads outside the write lock.** The rollup chunk's
  aggregation runs on a read-only handle; `BEGIN IMMEDIATE` wraps only the
  upsert of its result rows (worst outside-writer wait measured: 28 ms).
- **No write for nothing.** The idle forwarder stamped `data_sync_state`
  every 80 ms tick and on every append; now once a minute.
- **Every configuration write is bounded in one place**
  (`AppStore._bounded_write`, raising `StoreBusy`, mapped to 503 in
  `main.py`) — not one wrapped route out of twenty.
- **A module reads its own scope from its own store.** The batch trigger
  reader walked every workspace file it could find, unscoped and unindexed,
  every 2 s.

What comparable products (Ignition, PI, Telegraf) do and we now match:
the scan never blocks on storage; one writer owns the history file and
everyone else yields; rollups feed reports. What they also do and we do
not yet: keep configuration in a separate small file from the history
(a 2 KB save should never queue behind a 7 GB table). That is the one
structural change worth planning; a time-series DB, a message bus or more
processes are not.


## 13. A slow start is not a failed start — 2026-12-06

A customer edge (72 GB store, 13.5 GB telemetry, no retention policy) could
not be restarted. Opening the database took 13 s to 9 min on some starts;
the splash called that "did not respond ... may have failed" at 120 s, Retry
killed the backend mid-open, the crash path AND the 10 s supervisor each
started another one, and closing the splash left one running that nobody
watched. The parent-watch was armed only after the database open, so a
backend stuck in it outlived its app and held the file for every later start.

- **A running backend is starting, not failing.** Only a process that has
  ENDED is reported as a failure. While it runs, the splash says what it is
  doing and offers Keep waiting / Open the app now, and carries on by itself
  when it answers.
- **One owner for restarts, one start at a time.** During boot the splash
  owns restarts (no crash-respawn, no supervisor); `startBackend()` is
  single-flight and refuses once the app is closing. A child we stopped on
  purpose is never treated as a crash.
- **Stop means stopped.** Retry and Restart Backend wait for the old
  process to exit before starting the new one, and say so if it will not.
- **Arm the parent-watch first** (`app/__main__.py`), before any store opens.
- **A sweep that fails says so.** A leftover service that cannot be ended
  (started as administrator) is named to the operator, not silently skipped.
- Guards: `test_parent_watch_before_store_open.py`,
  `test_desktop_boot_scenarios.py` (drives the BUILT shell with a fake
  backend; needs no TrustNode running). Both are gate source checks.

Still open: WHY the first open is slow is not proven. The open is now timed
part by part (`first open of the store took ...` in backend.log). And without
a retention policy NOTHING is ever deleted - not history, logs, report
records or the telemetry file - and the low-disk emergency prune does not
run either. A deleted row frees pages; the file only shrinks by compaction,
which needs ~1.2x the file size free.

## 14. One customer day, measured — 2026-12-07/08

Everything below came from one customer edge (RIG 1/RIG 2, 117 tags @ 1 s,
80 GB store, 13.5 GB telemetry) over two days, and every item has a guard in
the gate that fails on the code as it was. The rule that paid for itself
again: **measure the running thing, then change the smallest surface.**

### The app must never hurt itself when a device misbehaves

The RIG 1 controller accepted the connection and returned ZERO symbols.
Our presence check was skipped because the table was empty, pycomm3 then
logged a traceback per tag per cycle (~100 KB/s), the worker closed the
session and uploaded the whole symbol table again every second, and the
watchdog restarted it every 30 s hiding the cause. Why the controller did
that is still NOT established (needs their `ab-connect` log line and a tag
search on that PLC). What is shipped (`plc_manager.py`, `main.py`,
`test_ab_fault_path.py`):

- an empty tag table is ONE error before any read, naming controller and
  programs; one `ab-connect ... controller= rev= keyswitch= tags= programs=`
  line per connect; pylogix names every slot's error;
- failed cycles back off 0/2/5/15/30 s (`_AB_BACKOFF_S`), a skipped cycle
  says "next attempt in Ns", the watchdog keeps the device's error beside
  its own; `logging.getLogger("pycomm3")` is CRITICAL;
- configured names are resolved to the controller's spelling (base, then
  UDT members) only when the exact name misses; exact names go byte-identical.

### Nothing a page polls may walk a big table

The Database Overview showed 0 B and Retention "measuring..." all evening;
`/sync/status` answered after 40 minutes. Measured on a 15M-row store:
`COUNT(*)` 1.7 s, **`SELECT MIN(id), MAX(id)` in ONE statement 3.0 s** (a
full scan - SQLite seeks only for a lone MIN or MAX), `MIN/MAX(ts_utc)` 4.0 s,
the seek forms 0.00 s. On the dev store the same shape is 0.19 s, which is
why two comments said "two index seeks" about a scan. Now
(`test_inspector_never_counts_big_tables.py`): the inspector is single-flight
with a 5 s cache, counts exactly below 100k ids and reports the rowid span
above it (`rows_estimated`), counts WITHOUT ROWID tables under a 0.5 s
budget; the census, row-cost measure and storage endpoint use two seeks.

### A background job must never hold the collector's file (again)

Caught by this gate's own 10-minute stage, not by a customer: four 5-11 s
collection holes exactly while retention pruned `telemetry_samples_raw`. The
subquery `WHERE sample_ts_utc<? LIMIT ?` had no usable index, so each chunk
AND the final "nothing left" probe scanned the 2.4 GB file inside a write
transaction, and the cycle's telemetry write waited 10 s behind it, plus
10 s more for its failure-audit row into the same locked file. Now the prune
walks per gateway through `ix_raw_gateway_ts` (0.000 s probe, 0.014 s per
5,000 rows), pauses as long as it held the lock, and the cycle write gives
up after 1 s (`CYCLE_WRITE_TIMEOUT_S`). `test_telemetry_prune_never_blocks_collector.py`.
Re-measured with a retention pass inside the window: cadence max 0.7 s, 0
holes, historian p95 0.48 s (was 11.5 s / 4 / 6.29 s).

### What a 120 s start really was, and what it was not

Traced every SQL statement of a real start: **706 statements, 1.0 s of SQL,
nothing reads history** - configuration rows, `LIMIT 1` probes, `MAX(id)`
seeks. The app does not "load the database". What did read the whole file
at start, all removed:

- `PRAGMA quick_check` over a staged `.compacted` copy before swapping it in
  (167 s per 5.1 GB measured -> ~45 min on their copy);
- `quick_check(1)` over the LIVE store whenever a `.pre_*` safety copy
  existed - and after every swap one did. The proof is now the weekly
  background check's `.boot_integrity.json`; nothing is read at start;
- the weekly background `quick_check` itself, 3 min after boot, saturating
  the disk under the collector: on a store over 4 GB it now runs only with
  `TRUSTNODE_BOOT_INTEGRITY_CHECK=always` (`/api/health`: `skipped_large`).

What remains is WAL replay after a kill (clean stops checkpoint) - send the
`[trustnode][boot] app_store: ... took` lines when a start is slow.

### Compaction: never a snapshot over a live file

"Compact" ran `VACUUM INTO` on the request thread (an hour on 80 GB; the
page timed out) and the copy was a SNAPSHOT that the next start swapped in
over a file that had kept collecting - everything since went into
`.pre_compaction_<stamp>` and the next start's proven-safety sweep deleted
that file. Now: "Compact" writes `trustnode_app_store.db.compact_requested`;
`compact_at_boot` does the copy at the next start with nothing open, born
`auto_vacuum=INCREMENTAL` so later space goes back online every minute
(25,000 pages/tick, yielding to the collector); a copy behind the live file
(`_copy_is_behind`: MAX(id) of history/logs, config versions, reports) is
refused and removed with the reason; `.pre_*` rows newer than the store are
merged back BEFORE the sweep. Keep every `.pre_compaction_*` file at the
customer until it has been merged. `test_compaction_never_loses_data.py`.
A one-day policy makes the FILE small only after one compaction: deleted
pages are reused, never returned, until then.

### Triggers: every operator, text values, and "paused" is not "dead"

Collection triggers knew `< <= > >=` only, dropped any rule whose value
was text on apply (saved, shown, gating nothing), and STRING tags never
reached the gate. `collection_schedule.condition_true` is the one comparator
(numbers as numbers, BOOL as 1/0, else trimmed case-insensitive text with
`==`/`<>`); rules keep their raw value; live values carry `value_text`; the
editor and the live cell match. Rules are scoped per gateway already
(`applies_to_gateway`). A gateway paused by a rule reads every cycle and
writes nothing; the status now carries `last_check_utc` and the "worker may
have died" banner leaves a `collection_blocked` gateway alone.
`test_collection_trigger_operators.py`, `test_paused_gateway_is_alive.py`.

### Tag discovery: every tag first, members with what is left

The members added for every element of an array of UDTs were emitted tag
by tag and spent the 5,000 budget on the first controller tags: measured 16
of 40 controller tags and 0 of 150 program tags offered. Two passes now:
every controller and program tag with its array elements, then members.

### Configuration in its own file (the §12 structural change)

`trustnode_config.db` beside the store holds the 25 configuration tables
(config_documents*, sync_*, auth_settings, tenant_aliases, retention_policy*,
scheduled_reports, report_templates, cp_*). Every connection ATTACHes it as
`cfg`; unqualified SQL is unchanged. Measured traps, all guarded
(`test_config_store_split.py`): an unqualified `CREATE TABLE IF NOT EXISTS`
makes a twin in main that SHADOWS the moved table (schema scripts go
through `qualify_config_ddl` at execution); unqualified `CREATE INDEX` on a
moved table fails; `BEGIN IMMEDIATE/EXCLUSIVE` locks EVERY attached file
(deferred transactions lock only what they write - config saves are
deferred, so a save completes in < 0.5 s while the history file is held).
Existing installations: `migrate_config_tables` runs at start in
`_resolve_db_path`, copies each table with verified counts, renames the
original `zz_moved_<t>` as the undo for one release; a restored pre-split
backup is split again and WINS. Backups stay one self-contained old-shape
file. Never show the operator a database size as a reason for anything;
`desktop/main.js` and the Retention page no longer do.

### Results, same build (2026-12-08 17:57 UTC, backend 17:55)

146 source checks PASS. Live dev workspace split at first start: 24
tables, 4,322 rows, 0.3 s; `trustnode_config.db` 1 MB; store construction
0.1 s. Gate stage with a retention pass inside its window: delivery 194%,
cadence p50 0.507 s / max 1.1 s, holes 0, historian freshness p95 0.53 s,
0 of 293 samples stale, 0 stalls, CPU p50 0%. The 09:13 build before this
day's second round ran a 7-hour soak clean (cadence max 0.7 s, 12,502
samples none stale). The customer's packaged-binary upgrade proof
(`test_upgrade_over_existing.py`, a copy of a real workspace): boots,
splits, loses nothing, second boot a no-op.

## 15. A cycle that succeeds can still hide a fault — 2026-12-08, evening

A customer backend.log: `get_plc_info failed: Link address not available
(01, 312)` twice a second, and in between, cadence lines persisting 54 tags
every cycle. The first driver failed to connect on both default routes, the
second read on slot 0, the cycle SUCCEEDED, so the fail counter reset and
nothing remembered the loser: about a second of every cycle went to failed
connects, forever, and the only trace was the library's own ERROR line. Same
log: `/sync/status took 5541 s` — callers that arrived before the FIRST
inspector snapshot existed had no last answer to be handed and waited on the
lock for the whole first walk of the store; the dashboard's trigger-window
reads at 32–124 s were that walk saturating the disk (the query itself
measured 0.69 s for 20,000 rows on 15M, index seek).

- **The driver that read last cycle goes first; the other is the fallback.**
  Whichever reads becomes the preference (`_ab_driver_pref`). Which library
  each one is stays in the backend log (`ab-driver ...`) — **the operator
  never sees a library name in a fault** (`_ab_public_error`).
- **A wrong slot is diagnosed, not retried.** Both drivers failing the
  default routes with a ROUTING status (link address, path destination
  unknown, port not available, invalid segment — never the bare
  "Connection failure" prefix, which also heads a busy controller's request
  timeout) probes slots 2–6, one slot per attempt, keeps the slot that
  answers as the preferred route, and otherwise says in plain words to put
  the slot in the address (`ip/2`). Discovery tries slots 1–6 the same way.
  The Devices banner keys on "no controller with tags".
- **A caller never waits for the first store walk.** With no snapshot to
  hand back it waits `INSPECTOR_WAIT_S` (2 s) and then answers
  `measuring: true` with empty sections; `/inspector` sends no inspector
  while measuring so the page keeps what it has; `/sync/status` carries the
  flag so a zero backlog is not read as fact.
- The dev app runs FROM `desktop/dist/win-unpacked`; `npm run dist` fails
  with "Access is denied" on `chrome_100_percent.pak` while it is open.
  Close the app before a build, and never kill an operator's app unasked.

Guards: `test_ab_fault_path.py` (sections 7–8), `test_inspector_never_counts_big_tables.py`
("the first walk after boot takes minutes"). Not proven by this build:
100–200 tags/s per gateway on a real controller — both drivers read a tag
list in one batched request, the gate's simulated gateways run at their
configured rate, and a real-controller measurement is the next step.

Results (gate on the running 20:13 UTC build, 150 source checks PASS, then
10 min): delivery 194.8%, cadence p50 0.505 s / max 0.7 s, holes 0,
historian freshness p95 0.51 s, 0 of 293 samples stale, boot health 200 at
4.0 s, zero boot failures. The simulated controller connected on its first
route; the new paths were exercised by the fakes in the guards, not by a
chassis with the CPU in slot 2 — that proof waits for the customer's log.

### Same night: the dev controller faulted, and it was my test

The "simulator" at 192.168.10.240 is a 1769-L33ER. A throughput test (four
workers connecting at once, each uploading the tag table and reading 200
tags a second, then a second driver forward-opening 200-tag reads on top of
the live gateway) filled its connection table - its last answers were
"Forward open failed" - and it took a Type 01 Code 61 non-recoverable
major fault. A plant controller must never be driven there by this edge.

- **Every CIP session this process opens goes through one gate**
  (`ab_session_attempt` / `ab_session_opened` / `ab_session_closed` in
  `plc_manager.py`): at most `TRUSTNODE_AB_SESSIONS_PER_MINUTE` (15) new
  sessions a minute to one host and `TRUSTNODE_AB_SESSIONS_MAX_OPEN` (8)
  held open, counted at the worker's two drivers, the backplane status
  probe and discovery. A refusal is a clear error on our side that names
  the host and the wait; it never reaches the controller. The customer
  log's two reconnects a second for hours is exactly the storm this stops.
- The slot probe tries ONE driver per slot; the backplane status is asked
  once per route per 5 minutes, never per attempt.
- **Never run a load test against a controller somebody is using**, and a
  throughput figure is a ceiling, not a recommendation: 800 tags/s over
  four gateways read in 195-281 ms per cycle on the L33ER - and that burst
  is what faulted it. `test_ab_fault_path.py` sections 9-10.

Results (gate on the running 22:17 UTC build, 150 source checks, 10 min):
delivery 195.3%, cadence p50 0.501 s / max 0.8 s, holes 0, freshness p95
0.51 s, 0 of 292 stale, boot health 200 at 4.5 s, CPU p50 0% / max 3% (the
earlier run's 59% was the gate's own report and surface load, not the app).

### 2026-12-09, from the 6 h soak: the telemetry prune's chunk

Soak 23:13-05:13 UTC on the 22:17 build: delivery 199.6%, cadence p50
0.501 s, holes 0, freshness p95 0.51 s, 0 of 10,738 stale, 44/44 surfaces,
the controller never reconnected. One finding: at 00:20 the daily prune of
the telemetry file (107,771 rows) took 31.75 s and the collector's
telemetry write gave up 13 times ("database is locked", charts unaffected -
the 1 s cut-off from §14 did its job). Cause, measured on a copy of the
2.36 GB file: the prune reused the app store's ADAPTIVE batch (grown to
20,000 there); one 5,000-row chunk holds that file's write lock 2.2 s,
1,000 rows 150-175 ms. The telemetry prune now has its own fixed chunk
(`TELEMETRY_PRUNE_CHUNK_ROWS`, 1,000); the pause after a chunk is still at
least the hold. The 0.014 s per 5,000 rows quoted in §14 was a smaller
file. `test_telemetry_prune_never_blocks_collector.py` grows the batch to
50,000 and asserts the telemetry file never sees it. A chunk cost scales
with the FILE, not the rows: measure on the real file size before trusting
a batch figure from another one.
Gate on the running 07:05 UTC build: 150 source checks, delivery 195.8%,
cadence p50 0.500 s / max 0.8 s, holes 0, freshness p95 0.51 s, 0 of 293
stale, boot health 200 at 3.6 s, log census none.

## 16. The developer master must always get back in — 2026-12-09

The owner was locked out of the portal (401, then a 423 lockout until
16:15 UTC after retries). Four things made the master unrecoverable, all in
code that read correctly:

- The master's only address was the placeholder `master@trustnode.local`,
  which the recovery-code flow refuses BY DESIGN (nobody reads mail there),
  so "Forgot password?" could never reach the owner.
- The login sent `<username>@trustnode.local` to Supabase whatever e-mail
  the account carried - typing the e-mail as the username doubled the
  domain and failed before the password was looked at.
- A code reset wrote the LOCAL user store only; the master is a
  control-plane row, so the recovery lookup never found it and a reset
  would have changed nothing in Supabase Auth, where its password lives.
- The password sat in clear text in four scripts in the repo since
  2026-05-18.

Now: an account with a real address is that address in Supabase Auth
(`_verify_against_supabase_auth(..., email)`); `_lookup_user_email` falls
back to the control plane across tenants; `/reset-password/code` pushes the
new password to Supabase with the verify token and succeeds when either
store that holds the account took it; no script carries a literal password
(`TRUSTNODE_MASTER_PASSWORD` from the developer's shell). The supported
recovery is `scripts/portal_master_recover.py`, run ON the portal server
with the service's environment: it makes the whole chain true (cp_tenants
default -> cp_users master/admin with the real e-mail -> Supabase Auth user
renamed to it, confirmed, unbanned, new password -> lite_profiles ->
lockout cleared) and asks for the e-mail and password at the prompt. A
customer's Lite user stays in its own tenant and sees only its edges;
nothing here touches that. `test_master_recovery_flow.py` guards all of it.

Where things are: portal https://trustnode.lsapps.app/portal (username
`master`, tenant `default`), cloud Lite https://trustnode.lsapps.app/lite/
(signs in by e-mail straight against Supabase, no lockout), Supabase
project `tsfreqjcrgbxdwvmxeuk`. The portal deploys on push to `main`.
Gate on the running build (2026-12-09): 151 source checks, delivery 196.8%,
cadence max 0.7 s, holes 0, freshness p95 0.49 s, CPU p50 6%, log census none.

## 17. Credentials live in Supabase; the host only hosts — 2026-12-09

Owner's design: "I don't want any login and credentials to be managed by
the VPS or locally, everything is to be managed by Supabase database, auth
and recovery, for both admin access to the portal ... and customer users
... the VPS is only hosting our app ... the cloud services should only be
available if a cloud database is configured in the edge and if the license
is loaded." And: the one-time code sent to the e-mail as a way to SIGN IN,
on the portal and on the Lite client view.

One module decides both questions (`services/cloud_services.py`):

- **`portal_mode()`** - the control plane resolves to `cloud`. Then
  `/api/auth/login` takes ONE path (`_portal_login`): the row from the
  control plane (any tenant, by username or e-mail), the password checked
  by Supabase Auth with the anon key, the session minted by the same
  `_finish_login` tail every path uses. No break-glass master, no local
  user store, no local hash. The Users page is Supabase FIRST, in the
  request, and a Supabase failure fails the request (`mirror_user_upsert_sync`,
  `mirror_user_delete_sync`); the control-plane row carries role, tenant and
  e-mail and a RANDOM hash, never the password, never blank. In cloud mode a
  control plane that cannot open is `ControlPlaneUnavailable`: every call
  answers 503 naming the cause and `/api/health.control_plane` says so -
  never the local file again (the "May snapshot" incident).
- **`edge_cloud_services_enabled()`** - a licence loaded (`package_key`) AND
  a cloud to talk to: a cloud database target, or the Supabase endpoints
  activation delivered (so a customer edge can still ask for a recovery
  code, the 2026-10-22 rule). Until then the Lite user mirror,
  the users puller, recovery codes and the Supabase login check make no
  request. Activation and the local edge-link endpoint stay ungated: that
  is how a licence arrives (section 7). The edge keeps signing in with no
  internet from its own cache, as the 2026-11-04 rule requires.
- **The code is a login, not only a recovery.** `/login-code/verify` takes
  `purpose`: `signin` mints a normal session; `recover` keeps the short
  `pwreset` session that opens "set your password". The login page offers
  "Email me a code" beside "Forgot password?"; the Lite page sends
  `signInWithOtp` (no user creation) and verifies with `verifyOtp` type
  `email`. **Supabase must send the code, not only a link: the Magic Link
  e-mail template needs `{{ .Token }}`** (Supabase -> Authentication ->
  Email templates). `CACHE_VERSION` moved to `tnlite-v60-email-code`.

Moving the control plane: `scripts/copy_control_plane_to_cloud.py` on the
portal server (dry run, then `--apply`): inserts only rows the cloud lacks,
never overwrites, re-counts, and refuses to call itself complete while any
table is short. Then the target is switched to cloud (Portal ->
Infrastructure). The only thing the host must know is which Supabase:
URL, anon key, service key. `test_portal_supabase_only.py` guards all of it.
Gate on the running build (2026-12-09, round 2): 152 source checks, delivery
196.5%, cadence max 0.7 s, holes 0, freshness p95 0.52 s, CPU p50 6%, log
census none; `/api/health.control_plane` on the dev edge: backend local,
cloud services off, reason no_cloud_database.

### Same day, round 3: the recovery e-mail is its own field

Owner: "the login username ... can be the user name or a email, and a
separated field as recovery email, that can be the same or different of
the login, this recovery one is the one that would get the recovery
code" - editable on the portal for developer admins and customer users
alike. `cp_users.recovery_email` (added by
`_ensure_cp_users_recovery_email_column` on first use, both stores),
`UserUpsertRequest.recovery_email`, the Users page's "Recovery e-mail"
field in both forms. **Supabase Auth holds the recovery e-mail**: the
account is created, renamed, verified at login and deleted under it
(`recovery_email or email`); codes and resets go to it first, then the
login e-mail, then the company contact. A login name may be any text -
Supabase never sees it. The master is set up by
`portal_master_recover.py` (login name, recovery e-mail and password at
the prompt; never in the repo or in notes). Guarded in
`test_portal_supabase_only.py` 2a. The edge-only session rule (section 9)
does not run in portal mode: the VPS host carries a customer tenant and
refused the developer admin with 403 minutes after the Supabase-only
login shipped - measured live, fixed in 9b01232.
Gate on the running build (2026-12-09, round 3): 152 source checks, delivery
196.3%, cadence max 0.7 s, holes 0, freshness p95 0.52 s.

### Same night, two traps measured on the live portal

- **A jsonb column comes back parsed.** `cp_users.modules_json` and
  `permissions_json` are `jsonb` in the cloud; psycopg returns a list / a
  dict, and `json.loads` on it raised `TypeError` - for ONE such row the
  WHOLE user list failed and every portal login answered 401. Older rows
  held double-encoded strings, which is why it never showed. The store
  reads JSON columns through `_json_value` (text, parsed, or
  double-encoded). Never `json.loads` a column the cloud store may return.
- **A one-off script must use the store the portal uses.**
  `portal_master_recover.py` built `ControlPlaneStore()` and wrote a local
  SQLite file the cloud-mode portal never reads; the login stayed 401
  until it used `app.state.control_plane_store`. The deploy ships
  `scripts/` with the app, but a script edited after the push has to be
  copied over by hand.
Gate on the running build (2026-12-09, round 4): 152 source checks, delivery
196.2%, cadence max 0.7 s, holes 0, freshness p95 0.51 s.

### 2026-12-10: four faults the owner hit on the live portal and Lite

- **A login name is matched without regard to case.** The owner typed the
  master's login name in lower case and got 401; `_cp_user_by_identifier`
  now tries an exact match, then a case-insensitive one, then the login
  e-mail, then the recovery e-mail.
- **Change password on the portal asks Supabase.** `/change-password`
  checked the current password against the row's hash, which on the portal
  is random on purpose - so it always answered `current_password_incorrect`.
  In portal mode it now goes to `_portal_change_password`: Supabase checks
  the current password (a code session is not asked for one), takes the new
  one under the recovery e-mail, and the row gets a fresh random hash.
- **The cloud Lite page signs in by login name.** It sent what was typed
  straight to Supabase as an e-mail, so only the recovery e-mail could ever
  work. `/api/auth/lite-session` (portal only, public, same rate limit and
  lockout as /login) resolves the account, runs the Supabase password grant
  with the recovery e-mail and returns the session Supabase minted; the page
  adopts it with `setSession`. The reply never names the e-mail. The
  one-time code on Lite still needs the recovery e-mail typed, since
  Supabase sends and checks it.
- **The cloud Lite bundle is a committed artefact.** The live page still
  said "Email me a magic link" after the code-login change shipped, because
  `web_cloud_readonly/lite/` is built by `scripts/build_lite_cloud_bundle.py`
  and committed - the push deployed the old copy. Rebuild it whenever
  `backend/static/lite_view/` changes; the guard checks the committed copy.
- The portal's Users table has "Login e-mail" and "Recovery e-mail" columns.
  Supabase Auth sends a code only to the one address its account holds (the
  recovery e-mail); a code to the login e-mail as well would need a second
  identity or our own mailer.

## 18. Collection that never needs a person, and a window that comes back — 2026-12-10

Two reports from existing installations: "after a few hours the window is
black and the app must be restarted", and "collection and the dashboard
skip seconds; historian and charts must match". Measured on the dev edge
against the real L33ER, and each cause guarded.

- **My session budget plus the watchdog stopped collection for five hours.**
  2026-12-09 11:43-16:48 UTC: 545 rows in the 12:00 hour instead of 7,200,
  none 13:00-16:00. The controller hung reads; the watchdog restarted the
  worker on "no successful read for 30 s"; its step 3 nulled the clients
  without `ab_session_closed`, so the budget counted phantom sessions ("8
  sessions already open") and refused every read until the app restarted -
  253 restarts. Now step 3 releases the count, and the watchdog decides on
  `is_hung()` (the run loop stopped iterating; `_last_loop_mono` is stamped
  every iteration, failed or not), not `is_stalled()`, which still drives
  the operator's "not collecting" status. A worker failing cleanly against a
  down controller is left to its own backoff. Guard: test_ab_fault_path.py
  section 11 (old code: phantom count 1,2,3,4,5,6 after six restarts).
  **Any counter that a worker increments must be released on EVERY path that
  discards the worker** - the watchdog's teardown is one of them.
- **The dashboard dropped a slow gateway's live rows.**
  `mergeHistorianRowsStable` threw away a whole batch more than 1.5 s older
  than the newest row of ANY gateway. An Allen-Bradley read stamps rows at its
  start, so beside a faster gateway 176 of 323 cycles reached the chart while
  the historian kept all of them. Removed; order per gateway::tag stays.
  Guard: test_dashboard_merge_keeps_slow_gateway.mjs. A replay of the live
  path must model each gateway reading SEQUENTIALLY - a replay that lets one
  worker's batches arrive out of order blames the wrong rule (it did, here).
- **The desktop shell had no handler for its page or graphics process
  dying.** Electron leaves a black window and logs nothing. `attachWindowRecovery`
  in desktop/main.js: page gone -> logged and reloaded (3 in 10 min, then a
  self-retrying recovery page); frozen 60 s -> restarted; graphics process
  gone -> repaint, twice in 10 min -> the next launch uses software
  rendering; repaint on resume, unlock and display change; `[window] metrics`
  (page/gpu/shell memory and CPU) every 10 minutes. Collection runs in
  trustnode-service.exe and never depended on the window. Guard:
  test_desktop_boot_scenarios.py S5 kills the MAIN window's page process on
  the built shell (the fake backend has no connection check: press the
  splash's Skip first, or the test kills the splash).
- **Validate on the real controller, beside the gate.** Scratchpad
  `core_monitor.py`: process memory/CPU every 30 s, the log census (read
  errors, timeouts, reconnects, budget refusals, watchdog restarts, window
  events), historian completeness per tag against the interval. The store
  writes `ts_utc` with a SPACE (`2026-12-10 11:14:23.012`) - a comparison
  with an ISO "T" string matches nothing and reads as an outage.
- test_report_chart_window.py flaked twice in the gate: its fixture ends at
  `now` but the check measured against the fetch time. Fixed in the test.

Results on the real L33ER, 10 minutes, 10:27 UTC build: gate PASS, delivery
197.0%, cadence max 0.6 s, holes 0, chart-feed p95 26 ms; every tag 1,200 of
1,200 rows at 0.5 s, longest step 0.56 s, including across a page-process
kill (reloaded in seconds); 0 read errors, 0 watchdog restarts, 0 budget
refusals; page memory 102-110 MB, service 205 MB flat.

## 19. A light dashboard: one batch per profile, no reload that blanks a chart — 2026-12-10

Reported at a customer: two machines, several dashboard profiles of 2-, 3-
and 5-series charts, some windowed by a test's start/stop trigger, carousel
on; switching profile was "incredibly slow", widgets loaded one by one, and
charts went Loading -> empty -> data. Measured on a customer-shaped store
(2 gateways x 60 tags x 6 h at 1 s, scratch only, bench backend on :8011):
one profile of 8 live + 2 trigger charts x 3 series = **70 requests, 27 MB,
last chart 4.4-5.7 s** on a fast PC. Causes and fixes, each guarded:

- **Every ask queued through the 4-at-a-time gate.** Asks made within 12 ms
  now travel as one `POST /api/app-store/historian/batch` (api.js
  `historianBatched`); the backend runs each item through the SAME route
  function as the single GET, with the caller's request, one read slot for
  the batch. Identical asks in flight share one answer. Any batch failure
  (an older backend: 404/405 -> off for 10 min) falls back to the single
  GET. The path is a READ in access_policy (`READ_POST_PATHS`), for the role
  check and the remote rule. Never batch a cloud-edge read.
- **The card fetched rows for charts LiveTagChart draws, and threw them
  away.** `drawnByLiveChart` is computed once before the fetch effects and
  reused at render (`usesLiveChart`); both effects return early for it.
- **A trigger chart loaded 5000 raw readings per series before its window
  was known, then the run again, then once more** - the seed set
  `seedBucketMs`, which fed `groupBucketMs`, which was a seed dependency.
  The seed now waits for the window (`trigResolved`) and depends on
  `explicitGroupBucketMs` only.
- **A reload cleared the chart first.** With data on screen the seed builds
  its history aside and swaps it in, keeping live rows that arrived
  meanwhile; "Loading" only for a chart that has never had data.
- **A profile switch rebuilt every chart from nothing.** `LIVE_CHART_STATE`
  keeps each live chart's buffers for 15 min, keyed by widget id and checked
  against its whole configuration; coming back draws at once.
- **/historian/trigger-window read and sorted 20,000 readings per call**
  (2.2 s avg). Same rule, newest-first in chunks, stops at the first false
  reading; 2 s shared answer. **Every carousel turn PUT the whole dashboard
  document** - `onCarouselSwitch` skips that save (a hand-picked profile
  still saves). The App-level 15 s trigger poll now runs only for legacy
  widgets with a top-level gateway_id (the only readers).

After: **2 requests, 5.9 MB, last chart drawable at 0.88 s** on the same
backend and store. Guards: test_dashboard_batch_and_trigger.py,
test_dashboard_profile_switch_light.mjs (fails 5 checks on the old code),
test_dashboard_charts_live_light.mjs now in the gate. Remaining weight: each
trigger chart still reads 5000 raw readings of its trigger tag to find the
window client-side (kept: it handles "stop when the same tag goes false",
which the server endpoint does not).
Gate on the running build, real L33ER, 10 min: 156 source checks PASS;
delivery 197.0%, cadence max 0.6 s, holes 0, chart-feed p95 29 ms,
freshness p95 0.50 s; every tag 1,261 rows at 0.5 s, longest step 0.56 s;
page 171-253 MB, service 222 MB flat.

## 20. Small widget fixes, no false gaps in reports, cheaper trigger and aggregate reads — 2026-12-10, evening

From the owner's list. Every change below is opt-in or exact: a saved widget
or template that uses none of it looks and computes exactly as before.

- **Dashboard widgets.** The footer and its status pill are hidden on the
  Dashboard page only; the status sits after "Historical" in the designer
  toolbar. New optional keys: `title_*` and `value_*` font size, colour,
  bold, italic; `divider_orientation`; `text_hide_card`; `header_rules: 2`
  (written on save - only then does an empty `header_parts` mean "none" and
  the OEE/batch inner titles hide, so an old widget changes only after it
  is saved again). The canvas is 4x finer (160x160) but **saved x/y/w/h
  stay whole 40-grid cells**, because `backend/static/lite_view` draws a
  hard-coded 40-column grid; sub-cell placement rides in
  `config.grid_fine`. Chart Y axes size from the labels they print, never
  wider than before. `test_dashboard_widget_style_options.mjs`.
- **A report trend has no gaps unless asked.** The thinning theory could
  not be reproduced - the gaps were real collection pauses. A line is
  continuous by default; `section.show_gaps` ("Break the line where
  collection stopped") breaks it only where consecutive READINGS are more
  than max(10 s, 3x median) apart. `test_report_chart_no_false_gaps.py`.
- **"Aggregate every N s" reads the minute rollup** when N is whole
  minutes (raw for the partial edge minutes and the un-rolled tail):
  identical buckets, 6 h 210 ms -> 25 ms on the bench store.
  `test_agg_bucket_rollup_exact.py`.
- **A trigger chart reads only where its start tag changed.** Simulated
  first: per-minute aggregates lose the exact start second (rejected);
  changes-only gives the same edges. `/historian/range?changes_only=1`
  returns each series' first row, every value/text change, and its newest
  row; an older edge ignores the flag and answers raw. A separate stop tag
  stays RAW - its first matching reading after the start closes the
  window, repeats included. `test_trigger_changes_only.py` drives the real
  `applyTriggerRows` over both (ignoring `value_text` fails 3 text cases).

Results on the running 19:16 build, real L33ER: 160 source checks PASS;
10 min delivery 197.0%, cadence max 0.6 s, holes 0, freshness p95 0.50 s;
every tag 1,441 of 1,441 rows at 0.5 s, max step 0.54 s, 0 errors or
reconnects. A heavy profile (24 series + 2 trigger charts) on the running
app: one batch 6.59 MB / ~0.4 s -> 2.78 MB / 0.26 s; each trigger read
2.07 MB -> 907 B. The first gate run failed "more than one gateway is
reporting" only because it started 17 s after launch and the app-metrics
source writes every 30 s - **let the app run a minute before the gate.**

## 21. A 6 h soak, and what it found — 2026-12-11

The 19:16 build ran 6 h on the real L33ER beside a feature probe (every
10 min: the changes-only trigger read against raw, rollup aggregates against
raw buckets, a heavy profile batch) and the process monitor, with the page
process killed once at 2 h. Gate PASS, 43,198 of 43,198 readings per tag,
36 of 36 probe cycles exact. Three things it found, all fixed:

- **The login screen polled for nothing and the window grew ~55 MB/h.**
  Nobody was signed in; the page process went 102 -> 306 MB (again after
  the reload). JS heap and DOM flat, no paint. Ruled out by measurement: the
  HTTP cache (disabled - same rate), the requests themselves (0.2-0.7 KB
  each, bounded), performance entries, localStorage. Blocking the three
  polls stopped it: gateway status every 2 s (401), the startup read
  retrying every 15 s (401), the device probe every 10 s (a TCP connection
  to every controller). Now none of them runs before sign-in; a 401 before
  sign-in makes the startup read WAIT and run once on sign-in - the SAME
  read, so saving still opens only after a successful read (and someone
  signed in and still refused keeps retrying). Measured on the built app:
  1.1 -> 0.3 MB/min. `test_login_screen_quiet.py`.
  **A signed-in window has not been measured yet** - that is the customer's
  case and the next thing to look at.
- **Diagnostics refreshed every 4 s**; once a minute now, Refresh reads at
  once (owner: "if we need, we use the refresh button").
- **An aggregate's "last" was ordered by the second, then by value TEXT.**
  Raw buckets and the rollup agreed with each other and were both wrong for
  two readings in a bucket's last second: 391 of 7,977 buckets at 0.5 s.
  Ordered by the millisecond now (same cost); stored first_ms/last_ms stay
  whole seconds, minutes already rolled keep their old value.
  `test_agg_bucket_rollup_exact.py` now checks against the true latest reading
  (old code: 53 of 119 wrong).
- **The gate filled the C: drive.** Checks leave their stores in %TEMP%:
  2,584 folders, 37.5 GB, plus four `python -m app` test backends left
  running since November, writing to them. C: reached 0.2 GB free under the
  soak (the live store is on C:); retention logged "disk critically low"
  but only ever pruned by the 1-day policy. Each gate check now gets its own
  TEMP, removed when it ends (measured: 134 folders before a full source
  stage, 134 after). Check `Get-PSDrive C` before a long run, and stop any
  backend a hand-run test leaves behind.
- **`git stash` rewrites LF sources as CRLF here**, and the App.jsx
  function-extraction tests then fail - it cost one 1.5 h source stage.
  Compare against `git show HEAD:path` copies instead.

Gate on the running 05:33 build: 161 source checks PASS; 10 min delivery
196.8%, cadence max 0.6 s, holes 0, freshness p95 0.50 s; every tag 1,437
rows, max step 0.53 s; login-screen window +3 MB in 10 min (was +11).
