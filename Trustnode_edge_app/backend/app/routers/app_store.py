from datetime import datetime, timezone
from typing import Any, Dict, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app.state import app_store, telemetry_service
from app.tenant import get_current_tenant

router = APIRouter(prefix="/api/app-store", tags=["app-store"])

# --------------------------------------------------------------------------
# Operator 2026-08-21 (BOUNDED READ SLOTS): heavy historian/live reads share a
# small number of slots so they can never fill the shared sync-handler pool.
# Seen in the field: 205-231 threads, 0% CPU, 15-22 MB/s page reads on the
# 8 GB store, and the cheap status/health endpoints starved behind them (the
# gateway footer showed "stopped" although collection was running). A request
# that cannot get a slot within _READ_SLOT_WAIT_S gets a fast 503 and the UI
# polls again; nothing else waits. Tunable via env for support.
# --------------------------------------------------------------------------
import os as _os_rs
import threading as _threading_rs
import time as _time_rs
import logging as _logging_rs
from fastapi import Depends as _Depends_rs, HTTPException as _HTTPException_rs

_READ_SLOTS = max(2, int(_os_rs.environ.get("TRUSTNODE_HISTORIAN_READ_SLOTS", "8") or "8"))
_READ_SLOT_WAIT_S = max(0.2, float(_os_rs.environ.get("TRUSTNODE_HISTORIAN_READ_SLOT_WAIT_S", "2") or "2"))
_read_slots = _threading_rs.BoundedSemaphore(_READ_SLOTS)
_read_slot_log = _logging_rs.getLogger("trustnode.historian-reads")
_read_slot_state = {"last_warn_mono": 0.0, "rejected": 0}


def _historian_read_slot():
    """FastAPI dependency: hold one of the bounded read slots for the handler."""
    if not _read_slots.acquire(timeout=_READ_SLOT_WAIT_S):
        _read_slot_state["rejected"] += 1
        now = _time_rs.monotonic()
        if now - _read_slot_state["last_warn_mono"] > 30.0:
            _read_slot_state["last_warn_mono"] = now
            _read_slot_log.warning(
                "historian read slots exhausted (%d slots busy > %.1fs) — %d request(s) rejected with 503 so far; "
                "slow chart/table queries are saturating the store",
                _READ_SLOTS, _READ_SLOT_WAIT_S, _read_slot_state["rejected"],
            )
        raise _HTTPException_rs(status_code=503, detail="historian busy — too many concurrent heavy reads; retry shortly")
    try:
        yield
    finally:
        try:
            _read_slots.release()
        except Exception:
            pass


def _normalize_host_header(request: Request) -> str:
    raw = str(request.headers.get("host") or "").strip().lower()
    if not raw:
        return ""
    # IPv6 bracketed: [::1]:8000
    if raw.startswith("["):
        end = raw.find("]")
        if end > 0:
            return raw[1:end]
    # host:port
    if ":" in raw:
        left, right = raw.rsplit(":", 1)
        if right.isdigit():
            return left
    return raw


def _resolve_prefer_cloud_reads(request: Request, prefer_cloud: str = "") -> bool:
    """Operator 2026-08-21 (LAN FULL-RUNTIME FIX): the old rule was "Host header
    is not localhost => cloud". That made every browser on the LAN
    (http://192.168.x.x:8088/trustnode/full/app/) read Supabase — or nothing —
    instead of the local historian, and it suppressed the canonical customer-DB
    route. Deployment intent is explicit now: the `?prefer_cloud=` query wins,
    then TRUSTNODE_PREFER_CLOUD_READS / app_settings.endpoint_mode (what the VPS
    and a hosted edge set). The request's host plays no part."""
    forced = str(prefer_cloud or "").strip().lower()
    if forced in {"1", "true", "yes", "on"}:
        return True
    if forced in {"0", "false", "no", "off"}:
        return False
    try:
        return bool(app_store._prefer_cloud_reads())
    except Exception:
        return False


# Domains that represent COMPANY ASSETS shared by every operator on the
# same edge. Their scope_key drops the trailing `|<username>` segment so
# everyone reading the same edge sees the same gateways, databases,
# meters, reports, alarm rules, etc.
#
# Per-user domains (NOT in this set) keep the full
# `tenant|customer|edge|username` key — app_settings and the user's personal
# preferences. NOTE: dashboards are NOT per-user; dashboard_configurations is in
# the shared set below so every operator on the edge sees the same dashboards.
_SHARED_EDGE_DOMAINS = frozenset({
    "gateway_configurations",   # physical PLC/OPC gateways
    "database_configurations",  # DB sinks for historian writes
    "power_management_config",  # power-meter device list
    "devices",                  # device catalog
    "triggers_limits",          # alarm rules
    "alarms_setup",             # alarm event log
    "reporting_setup",          # report templates + schedules
    "tags",                     # tag catalog
    "email_notifications",      # email server config
    # users_access MUST be edge-wide. Every operator on the same physical
    # edge logs into the same set of users; saving it per-user-scope
    # makes newly-created users invisible to the login endpoint (which
    # reads unscoped only) and breaks both 'admin creates user, user
    # logs in' AND 'activation creates admin, admin logs in'.
    "users_access",
    # Dashboards are also shared per user's explicit requirement: every
    # operator on the edge should see the same dashboards/charts; finer
    # personalisation (last-selected profile) lives in app_settings.
    "dashboard_configurations",
    # 2026-10-30: whether this machine listens on the LAN, on which scheme
    # and which interface, is a property of the MACHINE - every operator on
    # it shares one answer. It lived in the per-user app_settings and was
    # read from the unscoped table, which is two wrongs that cancelled out
    # until a second edge appeared in the same file.
    "lan_sharing",
})


def _build_scope_key(request: Request, bootstrap_hint: Dict[str, Any] | None = None,
                     *, domain: str | None = None) -> str:
    payload = getattr(request.state, "user_payload", {}) or {}
    username = str(payload.get("sub") or "").strip().lower()
    tenant_id = str(payload.get("tenant_id") or get_current_tenant() or "default").strip().lower()
    bootstrap = bootstrap_hint if isinstance(bootstrap_hint, dict) else {}
    if not bootstrap:
        try:
            bootstrap = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
        except Exception:
            bootstrap = {}
    app_settings = bootstrap.get("app_settings") if isinstance(bootstrap.get("app_settings"), dict) else {}
    edge_profile = app_settings.get("edge_profile") if isinstance(app_settings.get("edge_profile"), dict) else {}
    edge_id = (
        str(edge_profile.get("edge_id") or "").strip().lower()
        or str(app_settings.get("edge_id") or "").strip().lower()
    )
    # Last-resort fallback to the hostname-derived edge id. Without this
    # an edge whose app_settings hasn't been written yet (fresh install,
    # bootstrap interrupted mid-save, etc.) returns scope_key="" which
    # routes every save through the unscoped path and BREAKS the cloud
    # mirror — that's exactly how Lucas's dashboards stayed invisible to
    # Lite even after every other fix was applied.
    if not edge_id:
        try:
            edge_id = str(getattr(app_store, "_local_edge_id", "") or "").strip().lower()
        except Exception:
            edge_id = ""
    # Read customer_id from edge_profile.linked_customer_id (canonical),
    # then fall back to app_settings.customer_id (set by activation but
    # historically missing from edge_profile), then the bootstrap root.
    # Without this fallback, edges activated before the linked_*
    # fields were copied into edge_profile end up with a malformed
    # scope key 'tenant|-|edge' and the cloud mirror writes nothing
    # Lite can attach to a customer.
    customer_id = (
        str(edge_profile.get("linked_customer_id") or "").strip().lower()
        or str(app_settings.get("customer_id") or "").strip().lower()
        or str(bootstrap.get("customer_id") or "").strip().lower()
    )
    if not edge_id:
        return ""
    # Shared domains drop the user segment so every operator on the edge
    # reads/writes the same row.
    if domain and str(domain).lower() in _SHARED_EDGE_DOMAINS:
        # Canonicalised so a moving tenant segment cannot split this install's
        # configuration across two documents - one written, the other read.
        return app_store.canonical_scope_key(f"{tenant_id}|{customer_id or '-'}|{edge_id}")
    if not username:
        return ""
    # Same canonicalisation for the per-user scope: app_settings (theme, last
    # profile) suffered the identical split.
    return app_store.canonical_scope_key(
        f"{tenant_id}|{customer_id or '-'}|{edge_id}|{username}")


def shared_edge_scope_key() -> str:
    """The per-edge scope key, resolved WITHOUT a request.

    2026-08-23: the Lite surface served its bootstrap straight from
    app_store.get_bootstrap() — the UNSCOPED documents. Dashboards (and every
    other _SHARED_EDGE_DOMAINS entry) are stored per EDGE, so Lite read the
    empty unscoped row and showed a dashboard with no widgets while the full app
    showed three. Any surface that cannot build a user scope still needs this
    one, so it lives here rather than being reconstructed per caller.

    Returns "" when the edge has no identity yet, which callers treat as
    "nothing to overlay".
    """
    try:
        bootstrap = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
    except Exception:
        return ""
    settings = bootstrap.get("app_settings") if isinstance(bootstrap.get("app_settings"), dict) else {}
    profile = settings.get("edge_profile") if isinstance(settings.get("edge_profile"), dict) else {}
    edge_id = (str(profile.get("edge_id") or "").strip().lower()
               or str(settings.get("edge_id") or "").strip().lower())
    if not edge_id:
        try:
            edge_id = str(getattr(app_store, "_local_edge_id", "") or "").strip().lower()
        except Exception:
            edge_id = ""
    if not edge_id:
        return ""
    customer_id = (str(profile.get("linked_customer_id") or "").strip().lower()
                   or str(settings.get("customer_id") or "").strip().lower())
    tenant_id = str(settings.get("tenant_id") or get_current_tenant() or "default").strip().lower()
    # 2026-10-30: _build_scope_key canonicalises and this did not, so the same
    # install could compute one key per request and another for its site-level
    # domains - the split this whole helper exists to prevent.
    return app_store.canonical_scope_key(f"{tenant_id}|{customer_id or '-'}|{edge_id}")


def overlay_shared_edge_domains(bootstrap: Dict[str, Any]) -> Dict[str, Any]:
    """Overlay the per-edge shared documents onto an unscoped bootstrap.

    Read-only and best-effort: a surface that cannot resolve the scope keeps
    exactly what it already had.
    """
    if not isinstance(bootstrap, dict):
        return bootstrap
    key = shared_edge_scope_key()
    if not key:
        return bootstrap
    try:
        shared = app_store.get_bootstrap_scoped_or_shout(key, prefer_cloud_reads=False) or {}
    except Exception:
        return bootstrap
    for domain in _SHARED_EDGE_DOMAINS:
        if domain in shared:
            bootstrap[domain] = shared[domain]
    return bootstrap


def _require_admin(request: Request) -> str:
    """Operator 2026-08-21: these routes could delete the entire historian, and
    were gated in the BROWSER only — any authenticated viewer could call them
    directly. Same shape as routers/workspace.py:_require_admin."""
    payload = getattr(request.state, "user_payload", None) or {}
    role = str(payload.get("role") or "").strip().lower()
    if role != "admin":
        raise _HTTPException_rs(status_code=403, detail="admin role required")
    return str(payload.get("sub") or payload.get("username") or "admin")


class DomainSaveRequest(BaseModel):
    domain: str
    payload: Any
    actor: str = "system"
    # 2026-08-22: set ONLY by a deliberate operator action that empties a
    # collection (deleting the last widget, clearing a dashboard). Without it
    # the server refuses to blank a saved collection — see _guard_not_blanking.
    allow_empty: bool = False
    # 2026-08-30: set ONLY by a deliberate restore/import. The destructive-write
    # guard refuses a write that drops several configured items or that shares
    # no ids with what is stored - exactly the shape of a restore, so a restore
    # has to be able to say "yes, I mean it". The ordinary savers never send it.
    allow_replace: bool = False
    #: The version this client last READ for this domain. When present it is
    #: the whole authorisation: match it and any change is honoured, including
    #: an empty list; miss it and nothing is written. None means a caller that
    #: cannot supply one (cloud sync, scripts) and keeps the legacy checks.
    base_version: int | None = None


class BootstrapSaveRequest(BaseModel):
    data: Dict[str, Any] = Field(default_factory=dict)
    actor: str = "system"


class AppendRowsRequest(BaseModel):
    rows: list[dict[str, Any]] = Field(default_factory=list)


class HistorianRuleStatsRequest(BaseModel):
    rules: list[dict[str, Any]] = Field(default_factory=list)
    from_utc: str = ""
    to_utc: str = ""
    gateway: str = ""
    edge_id: str = ""
    prefer_cloud: str = ""
    data_filter: Any = None          # 2026-11-16: see services/historian_filter.py


class RetentionPolicyPayload(BaseModel):
    enabled: bool = False
    schedule_minutes: int = 60
    raw_keep_days: int = 7
    minute_keep_days: int = 30
    hour_keep_days: int = 180
    day_keep_days: int = 730
    # Operator 2026-06-20: sub-day TTLs. When > 0 the *_keep_minutes value
    # overrides the *_keep_days for that tier (lets the customer pick
    # "keep raw last hour" = raw_keep_minutes=60). 0 means "use days".
    raw_keep_minutes: int = 0
    minute_keep_minutes: int = 0
    hour_keep_minutes: int = 0
    day_keep_minutes: int = 0
    # 2026-10-19: default OFF. A cleanup used to copy the whole
    # database first without being asked - 13.85 GB on one install.
    # Turning it on is now a deliberate choice in the backup policy.
    backup_before_cleanup: bool = False
    max_delete_rows_per_run: int = 50000


class RetentionRunRequest(BaseModel):
    dry_run: bool = True
    actor: str = "manual"


class BackupCreateRequest(BaseModel):
    actor: str = "manual"
    label: str = ""


class BackupRestoreRequest(BaseModel):
    filename: str
    actor: str = "manual"


class CleanupDataRequest(BaseModel):
    mode: Literal["period", "last_hours", "last_day", "last_week", "last_month", "all"] = "last_day"
    actor: str = "manual"

class ForceSyncRequest(BaseModel):
    actor: str = "manual"


class ManualDataSyncRequest(BaseModel):
    from_utc: str
    to_utc: str
    max_rows: int = 20000
    include_logs: bool = False
    actor: str = "manual"


class ClearSyncQueueRequest(BaseModel):
    include_sent: bool = False
    actor: str = "manual"


class DropBacklogRequest(BaseModel):
    actor: str = "manual"

class ClearEdgeIngestQueueRequest(BaseModel):
    include_acked: bool = False
    actor: str = "manual"


class FullResetRequest(BaseModel):
    actor: str = "manual"
    clear_cloud_data: bool = True


@router.get("/bootstrap")
def get_bootstrap(request: Request) -> dict:
    # Bootstrap configuration must be served from local app-store authority
    # to keep cloud client UI consistent and avoid stale/slow cloud-read drift.
    prefer_cloud_reads = False
    user_scope = _build_scope_key(request)
    shared_scope = _build_scope_key(request, domain=next(iter(_SHARED_EDGE_DOMAINS)))
    # Start from the user-scoped view (which already overlays the global
    # bootstrap), then overlay the shared-edge scope so company assets
    # (gateways, DBs, alarm rules, …) are always the same for every user.
    if user_scope:
        data = app_store.get_bootstrap_scoped_or_shout(user_scope, prefer_cloud_reads=prefer_cloud_reads)
    else:
        data = app_store.get_bootstrap(prefer_cloud_reads=prefer_cloud_reads)
    if shared_scope and shared_scope != user_scope:
        try:
            shared = app_store.get_bootstrap_scoped_or_shout(shared_scope, prefer_cloud_reads=prefer_cloud_reads)
            for d in _SHARED_EDGE_DOMAINS:
                if d in shared:
                    data[d] = shared[d]
        except Exception:
            pass
    # Data Continuity (operator 2026-06-19): when the local historian
    # has rows under tenant_ids OTHER than the one this user is
    # currently logged in under, surface a non-blocking summary so the
    # UI can show a banner pointing at the Data Continuity page. We
    # only emit this when the decision is still pending — once the
    # operator has bridged / archived / discarded, app_settings stores
    # data_continuity.decision so the banner stays dismissed.
    # 2026-08-24: never serve a stored credential. The collector reads it from
    # the store directly; no browser needs it.
    for _dom in _DOMAIN_SECRET_FIELDS:
        if _dom in data:
            data[_dom] = _redact_domain_secrets(_dom, data[_dom])

    data_continuity: Dict[str, Any] = {}
    try:
        current = get_current_tenant()
        # PEEK, never scan: this runs on every application start. The full
        # query is a whole-historian scan (16 s live, growing) and holding
        # boot on it is what let the UI open with no configuration loaded.
        inventory = app_store.peek_historian_tenant_inventory() or []
        prior = [
            row for row in inventory
            if str(row.get("tenant_id") or "").strip().lower() != str(current or "").strip().lower()
            and int(row.get("row_count") or 0) > 0
        ]
        current_row = next(
            (row for row in inventory
             if str(row.get("tenant_id") or "").strip().lower() == str(current or "").strip().lower()),
            None,
        )
        # Has the operator already decided? Look at app_settings.data_continuity.
        app_settings = data.get("app_settings") if isinstance(data.get("app_settings"), dict) else {}
        decision = app_settings.get("data_continuity") if isinstance(app_settings.get("data_continuity"), dict) else {}
        already_decided = bool(decision.get("decided_at"))
        # Always include the inventory so the Data Continuity page can
        # render even after the decision was made (operator can change
        # their mind). `decision_pending` is the banner trigger.
        data_continuity = {
            "current_tenant_id": current,
            "current_row_count": int(current_row.get("row_count") or 0) if current_row else 0,
            "current_max_ts": str(current_row.get("max_ts") or "") if current_row else "",
            "prior_tenants": prior,
            "decision": decision or {},
            "decision_pending": bool(prior) and not already_decided,
        }
    except Exception:
        # Never let the continuity scan break bootstrap.
        data_continuity = {}
    # The version of each domain, taken from the scope that domain is WRITTEN
    # to - shared-edge domains live in the shared scope, personal ones in the
    # user scope. The client echoes these back as base_version, which is how a
    # save proves it is editing current state.
    versions: Dict[str, Any] = {}
    try:
        for _dom in list(data.keys()):
            _target = shared_scope if str(_dom).strip().lower() in _SHARED_EDGE_DOMAINS else user_scope
            if _target:
                versions[str(_dom)] = app_store.get_scoped_domain_version(_target, str(_dom))
    except Exception:
        versions = {}
    return {
        "ok": True,
        "tenant_id": get_current_tenant(),
        "scope_key": user_scope,
        "shared_scope_key": shared_scope,
        "data": data,
        "versions": versions,
        "data_continuity": data_continuity,
    }



def _users_access_hashes(doc: Any) -> Dict[str, str]:
    """{username: stored password field} for a users_access document.

    2026-10-30: the AuthStore mirror needs to know what the document held
    BEFORE a save, so it can tell a real password change from a hash that
    was simply sitting in the document. See
    auth_store.migrate_from_app_store_payload.
    """
    out: Dict[str, str] = {}
    if not isinstance(doc, dict):
        return out
    for u in (doc.get("users") or []):
        if not isinstance(u, dict):
            continue
        name = str(u.get("username") or "").strip()
        if name:
            out[name] = str(u.get("password") or "")
    return out


def _stored_users_access(scope_key: str) -> Any:
    """The users_access document as it stands right now, scope first."""
    try:
        if scope_key:
            cur = app_store.get_scoped_domain_payload(scope_key, "users_access")
            if isinstance(cur, dict):
                return cur
        bootstrap = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
        cur = bootstrap.get("users_access")
        return cur if isinstance(cur, dict) else None
    except Exception:
        return None

@router.put("/bootstrap")
def save_bootstrap(payload: BootstrapSaveRequest, request: Request) -> dict:

    # S2: the bootstrap save can carry users_access (it is mirrored into
    # AuthStore a few lines below), so the same admin rule applies here.
    if isinstance(payload.data, dict):
        for _dom in payload.data.keys():
            _guard_admin_only_domain(request, str(_dom), payload.data.get(_dom))
            _guard_shared_write_permission(request, str(_dom))
    # Split the bootstrap payload by scope: shared-edge domains go to the
    # per-edge scope key, personal domains to the per-user scope key. This
    # is what lets every operator on the same edge see the same gateways,
    # databases, alarm rules and DASHBOARDS. (Dashboards were per-user long ago;
    # they have been in _SHARED_EDGE_DOMAINS since the operator asked for one
    # shared set per edge. Only app_settings — theme, last-selected profile —
    # stays per user.)
    user_scope = _build_scope_key(request, payload.data if isinstance(payload.data, dict) else None)
    shared_scope = _build_scope_key(
        request, payload.data if isinstance(payload.data, dict) else None,
        domain=next(iter(_SHARED_EDGE_DOMAINS)),
    )
    if not user_scope and not shared_scope:
        versions = app_store.save_bootstrap(payload.data, actor=payload.actor)
        return {"ok": True, "tenant_id": get_current_tenant(), "scope_key": "", "versions": versions}

    versions: Dict[str, Any] = {}
    user_payload: Dict[str, Any] = {}
    shared_payload: Dict[str, Any] = {}
    for domain, value in (payload.data or {}).items():
        if not isinstance(domain, str) or not domain.strip():
            continue
        if domain.strip().lower() in _SHARED_EDGE_DOMAINS:
            # Same carry-forward as the single-domain save: a bootstrap write
            # that omits `profiles` must not wipe them (2026-08-23).
            shared_payload[domain] = _preserve_omitted_keys(shared_scope, domain, value)
        else:
            user_payload[domain] = _preserve_omitted_keys(user_scope, domain, value)
    if user_payload and user_scope:
        versions.update(app_store.save_bootstrap_scoped(user_scope, user_payload, actor=payload.actor))
    if shared_payload and shared_scope:
        versions.update(app_store.save_bootstrap_scoped(shared_scope, shared_payload, actor=payload.actor))
    # Operator 2026-06-18: same AuthStore mirror as /domain — multi-
    # domain saves can carry users_access too, mirror those into the
    # auth DB so newly-saved users can log in without a reboot.
    _bootstrap_prior_user_hashes = _users_access_hashes(
        _stored_users_access(shared_scope or user_scope))
    ua_payload = (payload.data or {}).get("users_access") if isinstance(payload.data, dict) else None
    if isinstance(ua_payload, dict):
        try:
            from app.state import auth_store as _auth_store
            _auth_store.migrate_from_app_store_payload(
                ua_payload, actor=f"ui_bootstrap_save:{payload.actor or 'admin'}",
                prior_hashes=_bootstrap_prior_user_hashes,
                default_tenant=app_store._current_tenant_id(),   # noqa: SLF001
            )
        except Exception:
            pass
    return {
        "ok": True, "tenant_id": get_current_tenant(),
        "scope_key": user_scope, "shared_scope_key": shared_scope,
        "versions": versions,
    }


# Domains whose payload holds a collection the operator built by hand, and the
# key that carries it. Losing one of these is losing work, so an empty write over
# a non-empty stored value is refused unless it is explicitly intended.
_PROTECTED_COLLECTIONS = {
    "dashboard_configurations": "widgets",
    "alarms_setup": "alarms",
    "triggers_limits": "triggers",
    "gateway_configurations": None,        # payload IS the list
    "database_configurations": None,
    "report_templates": None,
    "devices": None,
    "tags": None,
}


def _collection_len(domain: str, payload: Any) -> int | None:
    """Size of the protected collection in `payload`, or None when this domain
    is not protected / the payload has no such collection."""
    if domain not in _PROTECTED_COLLECTIONS:
        return None
    key = _PROTECTED_COLLECTIONS[domain]
    if key is None:
        return len(payload) if isinstance(payload, list) else None
    if isinstance(payload, dict) and isinstance(payload.get(key), list):
        return len(payload[key])
    return None


def _guard_admin_only_domain(request: Request, domain: str, payload: Any = None) -> None:
    """Writing a domain that carries accounts/roles/permissions is admin-only.

    2026-08-22 (S2): `users_access` reached this handler through PUT
    /api/app-store/domain and PUT /api/app-store/bootstrap, neither of which is
    under an admin-only URL prefix, so `_required_roles` classified it as
    ordinary configuration — allowed for `engineer`. The handler then mirrors the
    document into AuthStore, so a rewritten role took effect at the next login:
    an engineer could make themselves admin. The check follows the DOMAIN so no
    future endpoint can reopen it, and it applies on loopback too."""
    from app.services import access_policy as _access

    if not _access.admin_only_domain(domain):
        return
    payload_claims = {}
    try:
        token = _access.token_from_request(request)
        if token:
            from app.auth import decode_access_token
            payload_claims = decode_access_token(token) or {}
    except Exception:
        payload_claims = {}
    role = str(payload_claims.get("role") or "").strip().lower()
    if role in _access.ADMIN_ROLES:
        return
    # No verified session at all: the tray/desktop calls this on loopback before
    # a user signs in (activation, first-run restore). Allow only from loopback.
    if not payload_claims and not _access.request_is_remote(request):
        return
    _access.audit("config.admin_domain", outcome="denied", request=request,
                  payload=payload_claims, details={"domain": domain})
    raise _HTTPException_rs(
        status_code=403,
        detail=(f"Only an administrator may change '{domain}' — it holds user "
                f"accounts, roles and permissions."),
    )


# Domain -> the permission a non-admin needs to CHANGE it. Reading is governed
# separately (access_policy); this is only about writes to documents that every
# user on the edge shares, where one person's edit rewrites everyone's view.
_WRITE_PERMISSION_DOMAINS = {
    "dashboard_configurations": "custom_dashboards",
}


def _guard_shared_write_permission(request: Request, domain: str) -> None:
    """A shared document may only be rewritten by someone allowed to edit it.

    2026-08-22 (item 10): dashboards live in _SHARED_EDGE_DOMAINS, so they are
    one set per edge — which is what the operator wants, and also means any
    signed-in user who could open the dashboard could rearrange the admin's.
    Viewing follows `dashboard`; changing follows `custom_dashboards`.

    A user document written before that permission existed has no opinion on it,
    so the check falls back to `dashboard` and nobody silently loses editing —
    exactly the rule the frontend's canEditPage uses.
    """
    from app.services import access_policy as _access

    need = _WRITE_PERMISSION_DOMAINS.get(str(domain or "").strip().lower())
    if not need:
        return
    claims = {}
    try:
        token = _access.token_from_request(request)
        if token:
            from app.auth import decode_access_token
            claims = decode_access_token(token) or {}
    except Exception:
        claims = {}
    role = str(claims.get("role") or "").strip().lower()
    if role in _access.ADMIN_ROLES:
        return
    # No verified session: the tray writes on loopback during restore/first run.
    if not claims and not _access.request_is_remote(request):
        return
    perms = claims.get("permissions") if isinstance(claims.get("permissions"), dict) else {}
    if need in perms:
        allowed = bool(perms.get(need))
    else:
        try:
            from app.services import permission_catalog as _pc
            allowed = _pc.resolve(perms, "dashboard")
        except Exception:
            allowed = bool(perms.get("dashboard"))
    if allowed:
        return
    _access.audit("config.shared_write", outcome="denied", request=request,
                  payload=claims, details={"domain": domain, "needs": need})
    raise _HTTPException_rs(
        status_code=403,
        detail=("You can view the dashboards on this edge but not change them. "
                "An administrator grants 'Edit dashboards'."),
    )


# Keys a write may OMIT without meaning "delete this". The whole document is
# replaced on every save, so a client that does not know about a key would
# otherwise silently destroy it — which is how dashboards lost their saved
# layouts the moment any surface running an older bundle saved a widget.
# Only an EXPLICIT empty value clears these.
_PRESERVE_ON_OMIT = {
    "dashboard_configurations": ("profiles",),
}


# Secrets that live inside a configuration document. They are stored so the
# collector can use them, and REDACTED on the way out so a signed-in viewer
# reading /api/app-store/bootstrap cannot harvest them (2026-08-24). The
# sentinel is what the UI sends back when the operator did not retype it.
_SECRET_SENTINEL = "__set__"
_DOMAIN_SECRET_FIELDS = {
    "gateway_configurations": ("ifm_password",),
}


def _redact_domain_secrets(domain: str, payload: Any) -> Any:
    """Replace stored secrets with a sentinel before a document is served."""
    fields = _DOMAIN_SECRET_FIELDS.get(str(domain or "").strip().lower())
    if not fields or not isinstance(payload, list):
        return payload
    out = []
    for entry in payload:
        if not isinstance(entry, dict):
            out.append(entry)
            continue
        item = dict(entry)
        for key in fields:
            if item.get(key):
                item[key] = _SECRET_SENTINEL
        out.append(item)
    return out


def _restore_domain_secrets(scope_key: str, domain: str, payload: Any) -> Any:
    """Put the stored secret back when the client returned the sentinel.

    Without this, saving a gateway from a UI that only ever saw "__set__" would
    overwrite the real password with the sentinel and the block would stop
    authenticating.
    """
    fields = _DOMAIN_SECRET_FIELDS.get(str(domain or "").strip().lower())
    if not fields or not isinstance(payload, list):
        return payload
    try:
        if scope_key:
            # One document, read-only, off the global lock. Three of these
            # ran per save and each read EVERY domain; on a busy store that
            # alone pushed the save past the UI's 20 s timeout. The vetted
            # full-bootstrap path is still the fallback on a miss.
            stored = app_store.get_domain_for_scope_fast(scope_key, domain)
            if stored is None:
                stored = (app_store.get_bootstrap_scoped_or_shout(
                    scope_key, prefer_cloud_reads=False) or {}).get(domain)
        else:
            stored = (app_store.get_bootstrap(prefer_cloud_reads=False) or {}).get(domain)
    except Exception:
        return payload
    by_id = {}
    for entry in stored or []:
        if isinstance(entry, dict) and entry.get("id"):
            by_id[str(entry["id"])] = entry
    out = []
    for entry in payload:
        if not isinstance(entry, dict):
            out.append(entry)
            continue
        item = dict(entry)
        prev = by_id.get(str(item.get("id") or ""), {})
        for key in fields:
            if item.get(key) == _SECRET_SENTINEL:
                item[key] = prev.get(key, "")
        out.append(item)
    return out


def _preserve_omitted_keys(scope_key: str, domain: str, payload: Any) -> Any:
    """Carry forward keys the incoming write did not mention (2026-08-23).

    `profiles` is sent by the current app but not by an older bundle, the Local
    View or Lite. Without this, one save from any of them wipes every saved
    dashboard layout on the edge. Sending `profiles: []` still clears them,
    because that is an explicit instruction rather than an omission.
    """
    keys = _PRESERVE_ON_OMIT.get(str(domain or "").strip().lower())
    if not keys or not isinstance(payload, dict):
        return payload
    missing = [k for k in keys if k not in payload]
    if not missing:
        return payload
    try:
        if scope_key:
            # One document, read-only, off the global lock. Three of these
            # ran per save and each read EVERY domain; on a busy store that
            # alone pushed the save past the UI's 20 s timeout. The vetted
            # full-bootstrap path is still the fallback on a miss.
            stored = app_store.get_domain_for_scope_fast(scope_key, domain)
            if stored is None:
                stored = (app_store.get_bootstrap_scoped_or_shout(
                    scope_key, prefer_cloud_reads=False) or {}).get(domain)
        else:
            stored = (app_store.get_bootstrap(prefer_cloud_reads=False) or {}).get(domain)
    except Exception:
        return payload          # never block a save because the lookup failed
    if not isinstance(stored, dict):
        return payload
    merged = dict(payload)
    for k in missing:
        if k in stored:
            merged[k] = stored[k]
    return merged


def _guard_not_blanking(scope_key: str, domain: str, payload: Any, actor: str, allow_empty: bool) -> None:
    """Refuse to replace a non-empty saved collection with an empty one.

    The frontend has its own guard, but it can only cover the cases it knows
    about; on 2026-08-22 a hydrated session with zero rendered widgets wrote
    `widgets: []` over three saved widgets. This check is the backstop for every
    client, present and future."""
    incoming = _collection_len(domain, payload)
    if incoming is None or incoming > 0 or allow_empty:
        return
    try:
        if scope_key:
            # One document, read-only, off the global lock. Three of these
            # ran per save and each read EVERY domain; on a busy store that
            # alone pushed the save past the UI's 20 s timeout. The vetted
            # full-bootstrap path is still the fallback on a miss.
            stored = app_store.get_domain_for_scope_fast(scope_key, domain)
            if stored is None:
                stored = (app_store.get_bootstrap_scoped_or_shout(
                    scope_key, prefer_cloud_reads=False) or {}).get(domain)
        else:
            stored = (app_store.get_bootstrap(prefer_cloud_reads=False) or {}).get(domain)
    except Exception:
        return                      # never block a save because the check failed
    existing = _collection_len(domain, stored)
    if not existing:
        return
    msg = (f"Refused to clear {existing} saved item(s) in '{domain}': the request "
           f"carried an empty list. If this was intended, repeat the action from "
           f"the page that owns it (which sends allow_empty).")
    try:
        app_store.append_log_rows([{
            "level": "warning", "category": "config",
            "message": f"{msg} (actor={actor}, scope={scope_key or 'unscoped'})",
        }])
    except Exception:
        pass
    raise _HTTPException_rs(status_code=409, detail=msg)


# 2026-11-03: a page-driven write answers inside the page's window. The bound
# lives in app_store._bounded_write (every one of the twenty routes that write
# configuration goes through upsert_domain*), and main.py turns StoreBusy
# into a 503 that names [trustnode][lock-watchdog].


@router.put("/domain")
def save_domain(payload: DomainSaveRequest, request: Request) -> dict:
    # Shared domains (gateway_configurations, database_configurations,
    # power_management_config, dashboard_configurations, …) use a per-edge scope
    # so every operator on the same physical edge shares the company assets.
    # Personal domains (app_settings: theme, last-selected profile) keep the
    # per-user scope. See _SHARED_EDGE_DOMAINS for the authoritative list.
    _guard_admin_only_domain(request, str(payload.domain or "").strip(), payload.payload)
    _guard_shared_write_permission(request, str(payload.domain or "").strip())
    scope_key = _build_scope_key(request, domain=payload.domain)
    _domain_name = str(payload.domain or "").strip()
    # Captured BEFORE the write: what the stored document held, so the
    # AuthStore mirror below can tell a real password change from a hash
    # that was merely sitting in the document (see auth_store).
    _prior_user_hashes = (
        _users_access_hashes(_stored_users_access(scope_key))
        if _domain_name == "users_access" else {})
    _base = payload.base_version
    if _base is not None and scope_key:
        stored = app_store.get_scoped_domain_version(scope_key, _domain_name)
        if stored < 0:
            # Could not read the version - refuse rather than approve on
            # information we do not have.
            raise _HTTPException_rs(
                status_code=409,
                detail=("Could not read the stored version of %r, so this save was "
                        "not applied. Nothing has been changed - reload and try "
                        "again." % _domain_name))
        if int(_base) != int(stored):
            raise _HTTPException_rs(
                status_code=409,
                detail=("This page was editing version %d of %r but version %d is "
                        "stored, so someone or something else changed it first. "
                        "Nothing has been changed - reload to get the current "
                        "configuration, then redo your edit."
                        % (int(_base), _domain_name, int(stored))))
    # A client that proved it holds the current version may make ANY change,
    # including emptying the collection. Only unversioned callers still face
    # the blank-write check.
    if _base is None:
        _guard_not_blanking(scope_key, _domain_name, payload.payload,
                            str(payload.actor or ""), bool(payload.allow_empty))
    # Captured before the write, so the deleted-gateway comparison below sees
    # what was actually replaced.
    _prev_gateway_payload = (
        app_store.get_scoped_domain_payload(scope_key, _domain_name)
        if _domain_name == "gateway_configurations" and scope_key else None)
    payload.payload = _preserve_omitted_keys(scope_key, str(payload.domain or "").strip(), payload.payload)
    payload.payload = _restore_domain_secrets(scope_key, str(payload.domain or "").strip(), payload.payload)
    try:
        result = (
            app_store.upsert_domain_scoped(scope_key, payload.domain, payload.payload, actor=payload.actor,
                                           allow_replace=bool(payload.allow_replace))
            if scope_key
            else app_store.upsert_domain(payload.domain, payload.payload, actor=payload.actor)
        )
    except ValueError as exc:
        # The destructive-write guard refused: a save that would have dropped
        # several configured items at once. 409, not 500 - the request was
        # understood and deliberately declined, and the operator needs to SEE
        # that rather than have a silent failure look like a save.
        # HTTPException is imported under an alias in this module.
        raise _HTTPException_rs(status_code=409, detail=str(exc)) from exc
    # Deleting a gateway is a complete instruction: the worker must stop too.
    # Without this the operator deletes a gateway and is then told "Found
    # running gateway workers not mapped in this page" and "PLC unreachable -
    # waiting to reconnect" about the thing they just removed, and asked to
    # press "Stop All". Only ids that were stored and are now absent qualify,
    # so a gateway started ad-hoc through the API is never touched.
    # A power-meter save must reach the RUNNING meter. get_config() latches
    # after its first successful read, so without this the operator's change -
    # a new export sink, a changed register - sat in the database until the
    # next restart while every screen showed it as applied.
    if _domain_name == "power_management_config":
        try:
            from app.state import power_manager as _pm_reload
            _inv = getattr(_pm_reload, "invalidate_config_cache", None)
            if callable(_inv):
                _inv()
        except Exception:
            pass
    if _domain_name == "gateway_configurations":
        try:
            _before = _prev_gateway_payload if isinstance(_prev_gateway_payload, list) else []
            _before_ids = {str(g.get("id") or "").strip() for g in _before
                           if isinstance(g, dict) and str(g.get("id") or "").strip()}
            _after_ids = {str(g.get("id") or "").strip() for g in (payload.payload or [])
                          if isinstance(g, dict) and str(g.get("id") or "").strip()}
            _removed = _before_ids - _after_ids
            if _removed:
                from app.state import plc_manager as _pm
                _pm.deleted_gateway_ids |= _removed
                print("[trustnode][config] %d gateway(s) deleted; their workers will "
                      "stop: %s" % (len(_removed), ", ".join(sorted(_removed))), flush=True)
        except Exception:
            pass

    # 2026-09-02: a collection trigger is an instruction about what may be
    # WRITTEN, so it has to reach the workers that are doing the writing. A
    # worker holds its start-time configuration and nothing refreshed it, so a
    # trigger added while gateways were running gated nothing at all - the
    # operator's rule was saved, displayed, and ignored. Same shape as the
    # gateway-delete and users_access hooks above: the save is the event.
    if _domain_name == "triggers_limits":
        try:
            from app.state import plc_manager as _pm_tr
            _body = payload.payload if isinstance(payload.payload, dict) else {}
            _rows = _body.get("collection_triggers") or []
            _mode = str(_body.get("collection_trigger_mode") or "any")
            _n = _pm_tr.apply_collection_triggers(_rows, _mode)
            if _n:
                _enabled = [t for t in _rows if isinstance(t, dict)
                            and t.get("enabled", True)]
                print("[trustnode][config] collection triggers updated: %d rule(s), "
                      "mode=%s, applied to %d running gateway(s)"
                      % (len(_enabled), _mode, _n), flush=True)
        except Exception as _exc:
            # Never let this block the save - the rule is stored either way,
            # and it will be picked up at the next gateway start.
            print("[trustnode][config] could not apply triggers to running "
                  "workers: %r" % (_exc,), flush=True)

    # Operator 2026-06-18: mirror users_access changes into AuthStore so
    # users created/edited via the "Users and Access Control" UI can log
    # in immediately. AuthStore is the auth hot path; without this hook
    # a brand-new user could only log in after the next boot migration.
    # 2026-10-31: the power manager's threads no longer start on an edge that
    # is not licensed for Power Management. Meters are configured through THIS
    # endpoint, not /api/power - a workspace import and the UI's bootstrap
    # save both land here - so without this hook a configured meter collected
    # nothing until somebody happened to open the Power page. Caught by
    # test_export_files_e2e: "the meter writes a CSV: 0 row(s)".
    if str(payload.domain or "").strip() == "power_management_config":
        try:
            from app.state import power_manager as _pm
            _pm.ensure_started()
        except Exception:
            pass
    if str(payload.domain or "").strip() == "users_access":
        try:
            from app.state import auth_store as _auth_store
            _auth_store.migrate_from_app_store_payload(
                payload.payload if isinstance(payload.payload, dict) else None,
                actor=f"ui_save:{payload.actor or 'admin'}",
                prior_hashes=_prior_user_hashes,
                default_tenant=app_store._current_tenant_id(),   # noqa: SLF001
            )
        except Exception:
            # Never let a mirror failure block the legacy save path.
            pass
    return {"ok": True, "tenant_id": get_current_tenant(), "scope_key": scope_key, "result": result}


@router.post("/append/historian")
def append_historian(payload: AppendRowsRequest) -> dict:
    # Phase 3b (operator 2026-06-18): refuse data writes when the
    # license is expired (no active trial) or the signature is invalid.
    # The frontend already locks the UI in this state; this is the
    # data-layer enforcement so a customer can't keep collecting
    # historian data on an expired or tampered license.
    try:
        from app.services.license_gate import is_data_writes_allowed
        allowed, reason = is_data_writes_allowed()
        if not allowed:
            raise HTTPException(
                status_code=403,
                detail=f"data writes blocked: {reason}",
            )
    except HTTPException:
        raise
    except Exception:
        # License gate failure is never allowed to block data writes —
        # see the comment in license_gate.py.
        pass
    count = app_store.append_historian_rows(payload.rows)
    return {"ok": True, "tenant_id": get_current_tenant(), "count": count}


@router.post("/append/logs")
def append_logs(payload: AppendRowsRequest) -> dict:
    count = app_store.append_log_rows(payload.rows)
    return {"ok": True, "tenant_id": get_current_tenant(), "count": count}


@router.get("/historian", dependencies=[_Depends_rs(_historian_read_slot)])
def get_historian(
    request: Request,
    limit: int = 1000,
    gateway: str = "",
    device: str = "",
    tag: str = "",
    edge_id: str = "",
    prefer_cloud: str = "",
) -> dict:
    prefer_cloud_reads = _resolve_prefer_cloud_reads(request, prefer_cloud=prefer_cloud)
    # Protect cloud API from expensive oversized scans under high fan-out clients.
    safe_limit = max(50, min(int(limit or 1000), 1000 if prefer_cloud_reads else 5000))
    return {
        "ok": True,
        "tenant_id": get_current_tenant(),
        "rows": app_store.get_historian_rows(
            limit=safe_limit,
            prefer_cloud_reads=prefer_cloud_reads,
            gateway=gateway,
            device=device,
            tag=tag,
            edge_id=edge_id,
        ),
    }


# ---------------------------------------------------------------------------
# Data Continuity (operator 2026-06-19)
# ---------------------------------------------------------------------------
# Three endpoints power the Data Continuity page:
#   GET  /tenants/inventory     — per-tenant row counts + ts ranges
#   GET  /tenant-aliases        — list bridges for the current tenant
#   POST /tenant-aliases        — bridge / archive a prior tenant
#   DELETE /tenant-aliases/{id} — remove the bridge entirely
#
# Plus a small helper that the page calls AFTER the operator picks
# (bridge / archive / discard / later) so app_settings.data_continuity
# carries the decision and the banner stops appearing.


class TenantAliasUpsertRequest(BaseModel):
    alias_tenant_id: str
    reason: str = ""
    archived: bool = False


class DataContinuityDecisionRequest(BaseModel):
    choice: str  # 'bridge' | 'archive' | 'discard' | 'later'
    note: str = ""


@router.get("/tenants/inventory")
def get_tenant_inventory(request: Request) -> dict:
    """Per-tenant row count + ts range across the LOCAL historian. NOT
    tenant-scoped: explicitly returns every tenant_id so the operator
    can compare what's under the active tenant vs prior tenants."""
    try:
        inventory = app_store.list_historian_tenant_inventory() or []
    except Exception as exc:
        return {"ok": False, "error": str(exc), "rows": []}
    return {
        "ok": True,
        "current_tenant_id": get_current_tenant(),
        "rows": inventory,
    }


@router.get("/tenant-aliases")
def list_tenant_aliases(request: Request, include_archived: bool = False) -> dict:
    primary = get_current_tenant()
    rows = app_store.list_tenant_aliases(primary, include_archived=include_archived)
    return {"ok": True, "primary_tenant_id": primary, "rows": rows}


@router.post("/tenant-aliases")
def upsert_tenant_alias(payload: TenantAliasUpsertRequest, request: Request) -> dict:
    primary = get_current_tenant()
    user = ""
    try:
        user = str((getattr(request.state, "user_payload", {}) or {}).get("sub") or "")
    except Exception:
        user = ""
    return app_store.upsert_tenant_alias(
        primary_tenant_id=primary,
        alias_tenant_id=payload.alias_tenant_id,
        reason=payload.reason,
        actor=user,
        archived=payload.archived,
    )


@router.delete("/tenant-aliases/{alias_tenant_id}")
def delete_tenant_alias(alias_tenant_id: str, request: Request) -> dict:
    primary = get_current_tenant()
    return app_store.delete_tenant_alias(primary, alias_tenant_id)


@router.post("/data-continuity/decision")
def record_data_continuity_decision(payload: DataContinuityDecisionRequest, request: Request) -> dict:
    """Persist the operator's choice into app_settings.data_continuity
    so the bootstrap stops emitting decision_pending=true. This does NOT
    perform the choice — bridging happens via /tenant-aliases above;
    discarding is a separate endpoint that requires explicit confirm.
    This call only records that the choice was made."""
    choice = str(payload.choice or "").strip().lower()
    if choice not in {"bridge", "archive", "discard", "later"}:
        return {"ok": False, "error": "invalid_choice"}
    user = ""
    try:
        user = str((getattr(request.state, "user_payload", {}) or {}).get("sub") or "")
    except Exception:
        user = ""
    now = datetime.now(timezone.utc).isoformat()
    # Read current app_settings, merge, write back via the same scoped
    # path the rest of app_settings uses.
    scope = _build_scope_key(request, domain="app_settings")
    if scope:
        current = app_store.get_bootstrap_scoped_or_shout(scope) or {}
    else:
        current = app_store.get_bootstrap() or {}
    settings = dict(current.get("app_settings") or {})
    decision = dict(settings.get("data_continuity") or {})
    # Only stamp decided_at if this is a real decision (not "later").
    if choice != "later":
        decision["decided_at"] = now
        decision["decided_by_user"] = user
    decision["choice"] = choice
    decision["note"] = payload.note or ""
    settings["data_continuity"] = decision
    actor = f"data_continuity:{user or 'admin'}"
    if scope:
        app_store.upsert_domain_scoped(scope, "app_settings", settings, actor=actor)
    else:
        app_store.upsert_domain("app_settings", settings, actor=actor)
    return {"ok": True, "decision": decision}


@router.get("/historian/range", dependencies=[_Depends_rs(_historian_read_slot)])
def get_historian_range(
    request: Request,
    from_utc: str = "",
    to_utc: str = "",
    limit: int = 5000,
    offset: int = 0,
    gateway: str = "",
    device: str = "",
    tag: str = "",
    edge_id: str = "",
    prefer_cloud: str = "",
    data_filter: str = "",
    changes_only: str = "",
) -> dict:
    prefer_cloud_reads = _resolve_prefer_cloud_reads(request, prefer_cloud=prefer_cloud)
    safe_limit = max(50, min(int(limit or 5000), 10000 if prefer_cloud_reads else 50000))
    safe_offset = max(0, int(offset or 0))
    out = {
        "ok": True,
        "tenant_id": get_current_tenant(),
        "rows": app_store.get_historian_rows_range(
            from_utc=from_utc,
            to_utc=to_utc,
            limit=safe_limit,
            offset=safe_offset,
            prefer_cloud_reads=prefer_cloud_reads,
            gateway=gateway,
            device=device,
            tag=tag,
            edge_id=edge_id,
            data_filter=data_filter,
        ),
    }
    if str(changes_only or "").strip().lower() in ("1", "true", "yes"):
        out["rows"] = _historian_changes_only(out["rows"])
        out["changes_only"] = True
    return out


# 2026-12-10, measured on a customer-shaped store: a trigger chart found its
# run by reading the newest 5 000 raw readings of the trigger tag (1.66 MB of
# JSON per chart, per profile switch) to see where the value changed. The
# window only ever moves where the value changes, so the same rows minus the
# repeats give the chart the SAME edges: each series' first row, every row
# whose value or text differs from the one before it, and its newest row
# (the chart's "seen" marker). Order and fields are unchanged.
# scripts/test_trigger_changes_only.py.
def _historian_changes_only(rows: Any) -> list:
    if not isinstance(rows, list) or len(rows) < 3:
        return rows if isinstance(rows, list) else []

    def _ts(r: Any) -> str:
        return str((r.get("ts") or r.get("ts_utc") or "") if isinstance(r, dict) else "")

    order = sorted(range(len(rows)), key=lambda i: _ts(rows[i]))
    keep: set = set()
    last_of: Dict[Any, int] = {}
    prev_val: Dict[Any, Any] = {}
    for i in order:
        r = rows[i] if isinstance(rows[i], dict) else {}
        key = (str(r.get("gateway_id") or ""), str(r.get("tag") or r.get("tag_name") or ""))
        val = (r.get("value"), r.get("value_text"))
        if key not in prev_val or prev_val[key] != val:
            keep.add(i)
        prev_val[key] = val
        last_of[key] = i
    keep.update(last_of.values())
    return [rows[i] for i in sorted(keep)]


@router.get("/historian/trigger-window", dependencies=[_Depends_rs(_historian_read_slot)])
def get_historian_trigger_window(
    request: Request,
    gateway: str = "",
    tag: str = "",
    operator: str = "==",
    value: str = "",
    stop_gateway: str = "",
    stop_tag: str = "",
    stop_operator: str = "==",
    stop_value: str = "",
    lookback: int = 20000,
) -> dict:
    """When did this tag last BECOME true? (and, optionally, stop being needed)

    2026-10-28, requested: a dashboard chart whose X axis starts when a
    trigger fired - "only show the data and time range of start and end
    triggers, or resets when the start trigger starts so the operator can
    see the current batch or test".

    The answer is a RISING EDGE, not "is it true now": a start bit that has
    been high for an hour must still place the window at the moment it went
    high, otherwise every refresh would move the axis. So the rows are
    walked newest-first and the window opens at the last False->True
    transition.

    Returns from_utc="" when the condition has never been satisfied in the
    lookback - the caller decides what to show, and the dashboard falls back
    to its reading count rather than leaving an operator with a blank chart.
    """
    def _as_float(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def _holds(row, op, want_txt):
        want = _as_float(want_txt)
        raw = row.get("value")
        num = _as_float(raw)
        if num is None or want is None:
            # Text comparison for state tags that carry words.
            lhs = str(row.get("value_text") if row.get("value_text") not in (None, "") else raw or "").strip().lower()
            rhs = str(want_txt or "").strip().lower()
            if op in ("==", "=", "eq"):
                return lhs == rhs
            if op in ("!=", "<>", "ne"):
                return lhs != rhs
            return False
        if op in ("==", "=", "eq"):
            return num == want
        if op in ("!=", "<>", "ne"):
            return num != want
        if op in (">", "gt"):
            return num > want
        if op in (">=", "gte"):
            return num >= want
        if op in ("<", "lt"):
            return num < want
        if op in ("<=", "lte"):
            return num <= want
        return False

    def _edge(gw, tg, op, val):
        """Timestamp of the most recent False->True transition, or "".

        2026-12-10: the same rule - the last rising edge among the newest
        `lookback` readings, a run longer than the lookback starting at its
        oldest reading - but read NEWEST FIRST in chunks and stopped at the
        first false reading older than a true one. It used to read and sort
        all 20,000 readings on every call: 2.2 s average, 3.6 s max, measured
        on a customer-shaped store; a test that started 2 h ago at 1 s now
        reads about 7,200."""
        if not str(tg or "").strip():
            return ""
        _stamp = lambda r: str(r.get("ts_utc") or r.get("ts") or "")  # noqa: E731
        total = max(100, min(int(lookback or 20000), 50000))
        chunk = 2000
        run_oldest_true = ""
        seen = 0
        while seen < total:
            rows = app_store.get_historian_rows_range(
                from_utc="", to_utc="", limit=min(chunk, total - seen),
                offset=seen, prefer_cloud_reads=False, gateway=gw, device="", tag=tg,
                edge_id="",
            ) or []
            if not rows:
                break
            # Newest -> oldest. 2026-11-04: the rows carry `ts`, not `ts_utc`;
            # both keys are read.
            rows = sorted(rows, key=_stamp, reverse=True)
            for r in rows:
                if _holds(r, op, val):
                    run_oldest_true = _stamp(r)
                elif run_oldest_true:
                    return run_oldest_true      # the reading before the run was false
            seen += len(rows)
            if len(rows) < min(chunk, total - seen + len(rows)):
                break
        # The run reaches the end of the lookback (or of the data): it starts
        # at its oldest reading, as before. No true reading at all: "".
        return run_oldest_true

    # 2026-12-10: several charts of a profile usually share ONE trigger; the
    # same question within 2 s gets the same answer instead of another read.
    _tw_key = (str(get_current_tenant() or ""), gateway, tag, operator, value,
               stop_gateway, stop_tag, stop_operator, stop_value, int(lookback or 0))
    _tw_hit = _TRIGGER_WINDOW_CACHE.get(_tw_key)
    if _tw_hit and (_time_rs.monotonic() - _tw_hit[0]) < _TRIGGER_WINDOW_TTL_S:
        return dict(_tw_hit[1])
    start_at = _edge(gateway, tag, operator, value)
    stop_at = ""
    if str(stop_tag or "").strip() and start_at:
        # Only a stop AFTER the start closes the window; an older one is a
        # previous run and must not truncate this one.
        rows = app_store.get_historian_rows_range(
            from_utc=start_at, to_utc="", limit=max(100, min(int(lookback or 20000), 50000)),
            offset=0, prefer_cloud_reads=False,
            gateway=(stop_gateway or gateway), device="", tag=stop_tag, edge_id="",
        ) or []
        rows = sorted(rows, key=lambda r: str(r.get("ts_utc") or r.get("ts") or ""))
        prev = False
        for r in rows:
            now_true = _holds(r, stop_operator, stop_value)
            if now_true and not prev:
                stop_at = str(r.get("ts_utc") or r.get("ts") or "")
                break
            prev = now_true
    _tw_out = {"ok": True, "found": bool(start_at), "from_utc": start_at,
               "to_utc": stop_at}
    if len(_TRIGGER_WINDOW_CACHE) > 256:
        _TRIGGER_WINDOW_CACHE.clear()
    _TRIGGER_WINDOW_CACHE[_tw_key] = (_time_rs.monotonic(), dict(_tw_out))
    return _tw_out


_TRIGGER_WINDOW_CACHE: dict = {}
_TRIGGER_WINDOW_TTL_S = 2.0

# ---------------------------------------------------------------- batch
# 2026-12-10, measured on a customer-shaped store: one dashboard profile
# switch sent 70 requests (27 MB) through the page's 4-at-a-time gate; the
# last chart drew after 5.7 s on a fast PC, much longer at the customer.
# The page now sends the requests it would have sent - unchanged - as ONE
# batch. Each item runs the SAME route function the single GET runs, with
# the caller's own request (tenant, scope, remote rules identical), holding
# one read slot for the whole batch. Nothing new is computed here.
_BATCH_ROUTES: dict = {}
_BATCH_MAX_ITEMS = 60


def _batch_kwargs(fn, params: dict) -> dict:
    import inspect as _inspect
    out: dict = {}
    sig = _inspect.signature(fn)
    for name, prm in sig.parameters.items():
        if name == "request" or name not in params:
            continue
        raw = params.get(name)
        ann = prm.annotation
        try:
            if ann is int or (isinstance(prm.default, int) and not isinstance(prm.default, bool)):
                out[name] = int(float(raw))
            else:
                out[name] = "" if raw is None else str(raw)
        except Exception:
            out[name] = prm.default
    return out


@router.post("/historian/batch", dependencies=[_Depends_rs(_historian_read_slot)])
def historian_batch(request: Request, payload: Dict[str, Any]) -> dict:
    if not _BATCH_ROUTES:
        _BATCH_ROUTES.update({
            "range": get_historian_range,
            "agg": get_historian_agg,
            "trigger-window": get_historian_trigger_window,
            "stats": get_historian_stats,
        })
    items = payload.get("requests") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise _HTTPException_rs(status_code=400, detail="requests must be a list")
    results: Dict[str, Any] = {}
    for item in items[:_BATCH_MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        rid = str(item.get("id") or "")
        fn = _BATCH_ROUTES.get(str(item.get("path") or ""))
        if not rid:
            continue
        if fn is None:
            results[rid] = {"status": 404, "detail": "unknown path"}
            continue
        try:
            body = fn(request, **_batch_kwargs(fn, item.get("params") if isinstance(item.get("params"), dict) else {}))
            results[rid] = {"status": 200, "body": body}
        except _HTTPException_rs as exc:
            results[rid] = {"status": int(exc.status_code), "detail": str(exc.detail)}
        except Exception as exc:  # noqa: BLE001 - one bad item must not sink the batch
            results[rid] = {"status": 500, "detail": f"{type(exc).__name__}: {exc}"}
    if len(items) > _BATCH_MAX_ITEMS:
        for item in items[_BATCH_MAX_ITEMS:]:
            if isinstance(item, dict) and item.get("id"):
                results[str(item["id"])] = {"status": 413, "detail": "batch too large - send again"}
    return {"ok": True, "results": results}


@router.get("/historian/agg", dependencies=[_Depends_rs(_historian_read_slot)])
def get_historian_agg(
    request: Request,
    bucket: str = "minute",
    from_utc: str = "",
    to_utc: str = "",
    gateway: str = "",
    tag: str = "",
    source: str = "",
    limit: int = 50000,
    bucket_seconds: int = 0,
    data_filter: str = "",
) -> dict:
    """Operator 2026-06-17: serve pre-bucketed historian rows from the
    `historian_agg_<bucket>` tables (populated by the retention worker).
    Lets dashboards skip pulling 1 Hz raw rows when the window is wide
    (e.g. 24 h × Minute → 1 440 rows instead of ~17 000)."""
    safe_limit = max(50, min(int(limit or 50000), 100000))
    n_s = max(0, min(int(bucket_seconds or 0), 86400))
    if n_s > 0:
        # 2026-11-02: any N-second bucket - "average every 2 s over 3 h".
        return {
            "ok": True,
            "tenant_id": get_current_tenant(),
            "bucket": "%ds" % n_s,
            "rows": app_store.bucket_series_rows(
                from_utc=from_utc, to_utc=to_utc, gateway=gateway, tag=tag,
                bucket_seconds=n_s, limit=max(safe_limit, 200000), data_filter=data_filter),
        }
    if str(data_filter or "").strip():
        # 2026-11-16: the pre-aggregated grains are per tag and cannot answer a
        # filter on other tags; bucket in SQL instead (minute/hour/day in seconds).
        _grain = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}.get(str(bucket or "minute").lower(), 60)
        return {
            "ok": True,
            "tenant_id": get_current_tenant(),
            "bucket": bucket,
            "rows": app_store.bucket_series_rows(
                from_utc=from_utc, to_utc=to_utc, gateway=gateway, tag=tag,
                bucket_seconds=_grain, limit=max(safe_limit, 200000), data_filter=data_filter),
        }
    return {
        "ok": True,
        "tenant_id": get_current_tenant(),
        "bucket": bucket,
        "rows": app_store.get_historian_agg_rows(
            bucket=bucket,
            from_utc=from_utc,
            to_utc=to_utc,
            gateway=gateway,
            tag=tag,
            source=source,
            limit=safe_limit,
        ),
    }


@router.get("/historian/stats", dependencies=[_Depends_rs(_historian_read_slot)])
def get_historian_stats(
    request: Request,
    from_utc: str = "",
    to_utc: str = "",
    gateway: str = "",
    device: str = "",
    tag: str = "",
    edge_id: str = "",
    prefer_cloud: str = "",
    data_filter: str = "",
) -> dict:
    prefer_cloud_reads = _resolve_prefer_cloud_reads(request, prefer_cloud=prefer_cloud)
    return {
        "ok": True,
        "tenant_id": get_current_tenant(),
        "rows": app_store.get_historian_stats(
            from_utc=from_utc,
            to_utc=to_utc,
            gateway=gateway,
            device=device,
            tag=tag,
            edge_id=edge_id,
            prefer_cloud_reads=prefer_cloud_reads,
            data_filter=data_filter,
        ),
    }


@router.post("/historian/rule-stats")
def get_historian_rule_stats(
    payload: HistorianRuleStatsRequest,
    request: Request,
) -> dict:
    prefer_cloud_reads = _resolve_prefer_cloud_reads(request, prefer_cloud=payload.prefer_cloud)
    return {
        "ok": True,
        "tenant_id": get_current_tenant(),
        "rows": app_store.get_historian_rule_stats(
            rules=payload.rules,
            from_utc=payload.from_utc,
            to_utc=payload.to_utc,
            gateway=payload.gateway,
            edge_id=payload.edge_id,
            prefer_cloud_reads=prefer_cloud_reads,
            data_filter=payload.data_filter,
        ),
    }


@router.get("/live", dependencies=[_Depends_rs(_historian_read_slot)])
def get_live(request: Request, limit: int = 5000, edge_id: str = "") -> dict:
    prefer_cloud_reads = _resolve_prefer_cloud_reads(request)
    safe_limit = max(50, min(int(limit or 5000), 800 if prefer_cloud_reads else 5000))
    return {
        "ok": True,
        "tenant_id": get_current_tenant(),
        "rows": app_store.get_live_rows(limit=safe_limit, prefer_cloud_reads=prefer_cloud_reads, edge_id=edge_id),
    }


@router.get("/logs")
def get_logs(request: Request, limit: int = 2000, edge_id: str = "") -> dict:
    prefer_cloud_reads = _resolve_prefer_cloud_reads(request)
    safe_limit = max(50, min(int(limit or 2000), 1000 if prefer_cloud_reads else 5000))
    return {
        "ok": True,
        "tenant_id": get_current_tenant(),
        "rows": app_store.get_log_rows(limit=safe_limit, prefer_cloud_reads=prefer_cloud_reads, edge_id=edge_id),
    }


@router.get("/inspector")
def get_inspector(preview_limit: int = 10) -> dict:
    snap = app_store.get_inspector_snapshot(preview_limit=preview_limit)
    if isinstance(snap, dict) and snap.get("measuring"):
        # Nothing measured yet (the first walk after boot is still running):
        # the page keeps what it has rather than drawing an empty overview.
        return {"ok": True, "tenant_id": get_current_tenant(), "measuring": True}
    return {"ok": True, "tenant_id": get_current_tenant(), "inspector": snap}


@router.get("/tenant/context")
def get_tenant_context() -> dict:
    return {
        "ok": True,
        "tenant_id": get_current_tenant(),
    }


@router.get("/sync/mirror-check")
def get_sync_mirror_check() -> dict:
    return {"ok": True, "tenant_id": get_current_tenant(), "mirror": app_store.get_mirror_check()}


@router.get("/retention/policy")
def get_retention_policy() -> dict:
    return {"ok": True, "policy": app_store.get_retention_policy()}


@router.put("/retention/policy")
def set_retention_policy(payload: RetentionPolicyPayload, request: Request) -> dict:
    _require_admin(request)
    policy = app_store.set_retention_policy(payload.model_dump())
    return {"ok": True, "policy": policy}


@router.post("/retention/run")
def run_retention(payload: RetentionRunRequest, request: Request) -> dict:
    """Legacy endpoint. Delegates to the retention engine so the old button in
    the UI does the CORRECT thing (rollup-then-prune with safety floors) instead
    of the legacy job that deleted raw without ever aggregating it."""
    actor = _require_admin(request)
    try:
        from app.services.retention_engine import get_engine
        engine = get_engine()
        if engine is not None:
            return {"ok": True, "delegated": "retention_v2",
                    "summary": engine.run_once(reason=f"legacy:{actor}", dry_run=payload.dry_run)}
    except Exception as exc:
        return {"ok": False, "message": f"Retention engine unavailable: {exc}"}
    return {"ok": False, "message": "Retention engine unavailable."}


@router.get("/retention/runs")
def get_retention_runs(limit: int = 50) -> dict:
    return {"ok": True, "runs": app_store.get_retention_runs(limit=limit)}


@router.get("/backups")
def get_backups(limit: int = 200) -> dict:
    return {"ok": True, "rows": app_store.list_backups(limit=limit)}


@router.post("/backups/create")
def create_backup(request: Request, payload: BackupCreateRequest) -> dict:
    _require_admin(request)
    return app_store.create_backup(actor=payload.actor, label=payload.label)


@router.post("/backups/restore")
def restore_backup(request: Request, payload: BackupRestoreRequest) -> dict:
    _require_admin(request)
    return app_store.restore_backup(filename=payload.filename, actor=payload.actor)


@router.delete("/backups/{filename}")
def delete_backup(filename: str, request: Request) -> dict:
    _require_admin(request)
    return app_store.delete_backup(filename=filename)


@router.post("/cleanup-data")
def cleanup_data(request: Request, payload: CleanupDataRequest) -> dict:
    _require_admin(request)
    return app_store.cleanup_data(mode=payload.mode, actor=payload.actor)


@router.post("/sync/force")
def force_sync(payload: ForceSyncRequest) -> dict:
    return app_store.force_sync_now(actor=payload.actor)


@router.post("/sync/repair_scope")
def repair_scope(payload: ForceSyncRequest) -> dict:
    """Lightweight one-shot recovery endpoint. Repairs stale 'tenant|-|edge'
    scope keys to 'tenant|customer|edge' and re-mirrors Lite-visible scoped
    docs to the cloud. Does NOT run config/live/data outbox flushes, so the
    edge's auto-recovery doesn't pile work onto the periodic sync loop and
    doesn't slow Lite's realtime channel.
    """
    out = {"ok": True, "actor": payload.actor, "errors": []}
    try:
        app_store._repair_scope_keys_with_customer_id()
    except Exception as exc:
        out["errors"].append(f"repair_scope: {exc}")
    try:
        app_store._remirror_scoped_docs_to_cloud()
    except Exception as exc:
        out["errors"].append(f"remirror_scoped: {exc}")
    out["ok"] = not out["errors"]
    return out


@router.post("/sync/force-resync")
def force_resync() -> dict:
    """Synchronously re-run the boot remirror so the operator can push
    every locally-saved dashboard / alarm / trigger / gateway / device
    to cloud on demand. Returns the per-domain success / error breakdown
    AFTER the batch completes so the operator immediately sees what
    landed and what failed."""
    # Reset state so the response only reflects THIS batch.
    setattr(app_store, "_mirror_state", {"last_error": {}, "last_success_utc": {}, "attempts": {}})
    try:
        app_store._remirror_scoped_docs_to_cloud()  # synchronous
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    state = getattr(app_store, "_mirror_state", None) or {}
    return {
        "ok": True,
        "attempts": dict(state.get("attempts") or {}),
        "last_success_utc": dict(state.get("last_success_utc") or {}),
        "last_error": dict(state.get("last_error") or {}),
    }


@router.get("/sync/mirror-state")
def get_mirror_state() -> dict:
    """Diagnose the per-table config mirror. Returns the last_error,
    last_success_utc and total attempts for each Lite-mirrored domain
    (dashboard_configurations, alarms_setup, triggers_limits,
    gateway_configurations, devices). Lets the operator see exactly why
    a mirror upsert is failing without grepping the backend log.

    Output:
      {
        "ok": true,
        "cloud_target_configured": true,
        "attempts": { "dashboard_configurations": 12, ... },
        "last_success_utc": { "alarms_setup": "...", ... },
        "last_error": { "dashboard_configurations": "ProgrammingError: ..." }
      }
    """
    state = getattr(app_store, "_mirror_state", None) or {}
    try:
        cloud = app_store._get_cloud_database_target()
    except Exception:
        cloud = None
    return {
        "ok": True,
        "cloud_target_configured": bool(cloud),
        "cloud_target_host": str((cloud or {}).get("host") or ""),
        "attempts": dict(state.get("attempts") or {}),
        "last_success_utc": dict(state.get("last_success_utc") or {}),
        "last_error": dict(state.get("last_error") or {}),
    }


#: /sync/status is rebuilt from a whole-store snapshot; the dashboard polls
#: it every couple of seconds. 3 s of staleness on a backlog counter is
#: invisible; 11.5 s of blocked sockets is not.
_SYNC_STATUS_TTL_S = 3.0
_SYNC_STATUS_CACHE: dict = {"at": 0.0, "value": None}


@router.get("/sync/status")
def get_sync_status() -> dict:
    """Read-only summary of the cloud sync worker state.

    Returned shape matches the `summary` block of force_sync_now() but
    runs no flush. Includes whether telemetry-v1 is enabled, the live/data
    sync errors if any, and the historian/log backlog counts so the UI can
    decide whether to show the "big backlog" prompt.

    2026-10-30: this said "cheap enough for the UI to poll every 1-2
    seconds". Measured on an 8.27 GB store, with the dashboard's own
    pollers running: 11.5 s median, on loopback. get_inspector_snapshot()
    walks the store, and the UI asks for it every couple of seconds.
    A browser allows six connections per origin, so pollers this slow hold
    every socket and the operator's next save queues behind them until its
    retries are spent - which is the "No response from ..." banner.

    The numbers here are counters and backlogs. Being a few seconds old
    costs nothing, so the snapshot is reused for a moment instead of being
    rebuilt for every caller. Same shape of fix /api/health already has.
    """
    now = _time_rs.time()
    cached = _SYNC_STATUS_CACHE.get("at", 0.0)
    if cached and (now - cached) < _SYNC_STATUS_TTL_S:
        return _SYNC_STATUS_CACHE["value"]
    snap = app_store.get_inspector_snapshot(preview_limit=0) or {}
    outbox = snap.get("sync_outbox_status") or {}
    data_sync = snap.get("data_sync") or {}
    sync_target = snap.get("sync_target") or {}
    # Pull telemetry-v1 state via the same service singleton the routers
    # already use so the UI sees a consistent picture.
    try:
        v1_summary = telemetry_service.sync_summary() if hasattr(telemetry_service, "sync_summary") else {}
    except Exception:
        v1_summary = {}
    out = {
        "ok": True,
        # True while the first store walk after boot is still running: the
        # backlog figures below are then placeholders, not measurements.
        "measuring": bool(snap.get("measuring")),
        "config_pending": int(outbox.get("pending") or 0),
        "config_failed": int(outbox.get("failed") or 0),
        "config_sent_total": int(outbox.get("sent") or 0),
        "historian_backlog": int(data_sync.get("historian_backlog") or 0),
        "logs_backlog": int(data_sync.get("logs_backlog") or 0),
        "historian_synced_total": int(data_sync.get("total_historian_synced") or 0),
        "logs_synced_total": int(data_sync.get("total_logs_synced") or 0),
        "last_config_sync_utc": str(sync_target.get("last_sync_utc") or ""),
        "last_data_sync_utc": str(data_sync.get("last_data_sync_utc") or ""),
        "last_config_error": str(sync_target.get("last_error") or ""),
        "last_data_error": str(data_sync.get("last_data_error") or ""),
        "cloud_target": {
            "name": str(sync_target.get("name") or ""),
            "host": str(sync_target.get("host") or ""),
            "enabled": bool(sync_target.get("enabled")),
        },
        # 2026-10-27: whether a cloud DATABASE is actually configured, which
        # is NOT what `cloud_target.enabled` says. On an edge with no customer
        # database at all, that flag still reads True because the built-in
        # "Automatic Cloud Config Sync" pseudo-target is enabled and carries
        # no host - so anything gated on it fires on a machine with nowhere
        # to sync to. A backlog is only a decision for the operator when
        # there is somewhere for it to go.
        "cloud_database_configured": bool(_cloud_database_configured()),
        "telemetry_v1": v1_summary,
    }
    _SYNC_STATUS_CACHE["value"] = out
    _SYNC_STATUS_CACHE["at"] = _time_rs.time()
    return out


def _cloud_database_configured() -> bool:
    """Is there a cloud database for data to sync INTO?

    Deliberately the same resolver the historian routing uses, so the UI and
    the write path can never disagree about whether a cloud exists.
    """
    try:
        return bool(app_store._get_cloud_database_target())   # noqa: SLF001
    except Exception:
        return False


@router.get("/sync/health")
def get_sync_health() -> dict:
    """Operator-friendly health summary of the cloud data plane.

    Designed for monitoring UIs (and humans during incident triage). Wraps
    /sync/status with a 'healthy'/'degraded'/'down' verdict so you don't
    have to interpret half a dozen counters at once. Also returns the
    absolute app_store_db path so support sessions can immediately tell
    which DB the running backend is using — the portable EXE / install
    split-state issue was diagnosed entirely by hunting for the live DB
    among temp directories.
    """
    import os as _os
    snap = app_store.get_inspector_snapshot(preview_limit=0) or {}
    data_sync = snap.get("data_sync") or {}
    sync_target = snap.get("sync_target") or {}
    outbox = snap.get("sync_outbox_status") or {}

    cloud_enabled = bool(sync_target.get("enabled"))
    data_err = str(data_sync.get("last_data_error") or "")
    cfg_err = str(sync_target.get("last_error") or "")
    backlog = int(data_sync.get("historian_backlog") or 0)
    last_sync_utc = str(data_sync.get("last_data_sync_utc") or "")

    age_seconds: int | None = None
    if last_sync_utc:
        try:
            from datetime import datetime, timezone
            txt = last_sync_utc.replace("Z", "+00:00")
            if " " in txt and "T" not in txt:
                txt = txt.replace(" ", "T")
            dt = datetime.fromisoformat(txt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_seconds = int((datetime.now(timezone.utc) - dt).total_seconds())
        except Exception:
            age_seconds = None

    # Verdict heuristic — generous on first-boot windows where last_sync is
    # empty but no errors are recorded either.
    if not cloud_enabled and not data_err and not cfg_err:
        verdict = "disabled"
    elif data_err or cfg_err:
        verdict = "degraded"
    elif backlog > 0 and age_seconds is not None and age_seconds > 300:
        verdict = "degraded"
    else:
        verdict = "healthy"

    db_path = ""
    try:
        db_path = _os.path.abspath(getattr(app_store, "_db_path", "") or "")
    except Exception:
        db_path = ""

    return {
        "ok": True,
        "verdict": verdict,
        "cloud_target_enabled": cloud_enabled,
        "cloud_target_name": str(sync_target.get("name") or ""),
        "cloud_target_host": str(sync_target.get("host") or ""),
        "historian_backlog": backlog,
        "logs_backlog": int(data_sync.get("logs_backlog") or 0),
        "config_pending": int(outbox.get("pending") or 0),
        "last_data_sync_utc": last_sync_utc,
        "last_data_sync_age_seconds": age_seconds,
        "last_data_error": data_err,
        "last_config_error": cfg_err,
        "total_historian_synced": int(data_sync.get("total_historian_synced") or 0),
        "app_store_db_path": db_path,
    }


@router.post("/sync/manual-period")
def manual_period_sync(payload: ManualDataSyncRequest) -> dict:
    return app_store.manual_sync_data_period(
        from_utc=payload.from_utc,
        to_utc=payload.to_utc,
        actor=payload.actor,
        max_rows=payload.max_rows,
        include_logs=payload.include_logs,
    )


@router.post("/sync/queue/clear")
def clear_sync_queue(payload: ClearSyncQueueRequest) -> dict:
    return app_store.clear_sync_queue(actor=payload.actor, include_sent=payload.include_sent)


@router.post("/sync/backlog/drop")
def drop_sync_backlog(payload: DropBacklogRequest) -> dict:
    return app_store.drop_data_backlog(actor=payload.actor)

@router.post("/sync/edge-ingest/clear")
def clear_edge_ingest_queue(payload: ClearEdgeIngestQueueRequest) -> dict:
    return telemetry_service.clear_outbox(include_acked=payload.include_acked, actor=payload.actor)


@router.post("/reset/full")
def reset_full(request: Request, payload: FullResetRequest) -> dict:
    _require_admin(request)
    return app_store.reset_all_data_and_config(actor=payload.actor, clear_cloud_data=payload.clear_cloud_data)
