from datetime import datetime, timezone
import logging
import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
import requests

from app.state import app_store, control_plane_store, telemetry_service
from app.tenant import get_current_tenant, normalize_tenant_id

# Operator 2026-06-30: file uses `logger.warning(...)` in several places
# (license_signature, carry_forward_scope_configs, module_configs
# enrichment, license bundle persist). Previously these only ran on
# error paths so the missing import didn't fire, but the new always-on
# enrichment path tripped NameError → 500 on the license-check route.
logger = logging.getLogger("trustnode.control_plane")

import time as _time
from collections import defaultdict as _defaultdict

from app.services import recovery_codes

router = APIRouter(prefix="/api/control-plane", tags=["control-plane"])

#: One reply for every outcome of a public reset request. A response that
#: differs for "no such user" is a free account-enumeration oracle, and this
#: endpoint takes no credentials.
_GENERIC_RESET_REPLY = (
    "If that account exists and has a registered email, a code has been sent to it."
)

#: Public, unauthenticated and it sends email - so it is rate limited per IP.
_PUBLIC_RESET_HITS: dict[str, list[float]] = _defaultdict(list)
_PUBLIC_RESET_WINDOW_S = 300.0
_PUBLIC_RESET_MAX = 5


def _existing_customer(tenant_id: str | None, customer_id: str) -> bool:
    """Does this customer already exist? Create and edit are one endpoint."""
    cid = str(customer_id or "").strip()
    if not cid:
        return False
    try:
        for row in control_plane_store.list_customers(tenant_id=tenant_id) or []:
            if str(row.get("customer_id") or "") == cid:
                return True
    except Exception:
        return True      # cannot tell -> treat as an edit, never block a save
    return False


def _registered_email(tenant_id: str, username: str) -> str:
    """Where a recovery code for this user should go.

    The user's own address first; failing that, the COMPANY address on their
    customer record.

    2026-10-20, decided: "every user locally or in the cloud ... need a email
    for future recovery. The company when created in the portal need a email;
    when users doesn't have email registered the recovery should go to the
    company email registered."

    That fallback is what makes the feature usable at all here. Measured the
    same day, not one portal account could receive a code: three had no
    address, and the other two were <user>@trustnode.local placeholders that
    nobody reads. An administrator with a real company address can now
    recover a colleague who never had one.

    Scoped on purpose: resolving a username across tenants would let a
    recovery request in one customer reach another customer's address.
    """
    uname = str(username or "").strip().lower()
    if not uname:
        return ""
    customer_id = ""
    for row in control_plane_store.list_users(tenant_id=tenant_id) or []:
        if str(row.get("username") or "").strip().lower() != uname:
            continue
        own = str(row.get("email") or "").strip()
        if recovery_codes.is_deliverable(own):
            return own
        customer_id = str(row.get("customer_id") or "").strip()
        break
    else:
        return ""           # no such user in this tenant
    # The user has no usable address: fall back to their company's.
    try:
        for cust in control_plane_store.list_customers(tenant_id=tenant_id) or []:
            if customer_id and str(cust.get("customer_id") or "") != customer_id:
                continue
            company = str(cust.get("contact_email") or "").strip()
            if recovery_codes.is_deliverable(company):
                return company
    except Exception:
        pass
    return ""


def _check_public_reset_rate(request: Request) -> None:
    ip = str(getattr(request.client, "host", "") or "unknown")
    now = _time.time()
    hits = [t for t in _PUBLIC_RESET_HITS[ip] if now - t < _PUBLIC_RESET_WINDOW_S]
    if len(hits) >= _PUBLIC_RESET_MAX:
        _PUBLIC_RESET_HITS[ip] = hits
        raise HTTPException(
            status_code=429,
            detail="Too many recovery requests. Try again in a few minutes.")
    hits.append(now)
    _PUBLIC_RESET_HITS[ip] = hits



def _is_same_origin_as_request(base_url: str, request: Request) -> bool:
    try:
        b = str(base_url or "").strip().rstrip("/").lower()
        if not b:
            return False
        req_origin = f"{request.url.scheme}://{str(request.headers.get('host', '')).strip()}".rstrip("/").lower()
        return b == req_origin
    except Exception:
        return False


def _resolve_cloud_control_plane_base(request: Request) -> str:
    """Resolve the cloud control-plane base URL WITHOUT any hardcoded host, so
    the deployment can be re-hosted without editing/rebuilding the app.

    Priority (2026-07-15):
      1. env TRUSTNODE_CONTROL_PLANE_URL (ops override)
      2. local app_settings cloud_url / cloud_api_url — populated on the edge from
         the ACTIVATION CODE (see edge_link_local_finalize), never a literal
      3. local app_settings.infrastructure_endpoints.cloud_api_url (same source)
      4. a NON-localhost request's own origin (this is the portal calling itself)

    On a localhost request with nothing configured we return "" — the caller then
    reports 'cloud not configured' rather than pointing at a fixed host. A fresh
    edge learns its URL from the activation code before it ever needs this.
    """
    explicit = str(os.getenv("TRUSTNODE_CONTROL_PLANE_URL") or "").strip().rstrip("/")
    if explicit:
        return explicit
    try:
        boot = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
        settings = boot.get("app_settings") if isinstance(boot, dict) else {}
        if isinstance(settings, dict):
            from_settings = str(settings.get("cloud_url") or settings.get("cloud_api_url") or "").strip().rstrip("/")
            if from_settings:
                return from_settings
            infra = settings.get("infrastructure_endpoints")
            if isinstance(infra, dict):
                from_infra = str(infra.get("cloud_api_url") or "").strip().rstrip("/")
                if from_infra:
                    return from_infra
    except Exception:
        pass
    host = str(request.headers.get("host", "")).split(":")[0].strip().lower()
    if host in {"127.0.0.1", "localhost", "::1"}:
        # No hardcoded fallback by design — an unconfigured edge has no cloud URL
        # until it applies an activation code that carries one.
        return ""
    return f"{request.url.scheme}://{host}".rstrip("/")


class TenantUpsertRequest(BaseModel):
    tenant_id: str
    name: str
    status: str = "active"
    primary_domain: str = ""
    timezone: str = "UTC"
    metadata: dict[str, Any] = Field(default_factory=dict)


class CustomerUpsertRequest(BaseModel):
    customer_id: str = ""
    company_name: str
    contact_email: str = ""
    status: str = "active"
    metadata: dict[str, Any] = Field(default_factory=dict)


class EdgeUpsertRequest(BaseModel):
    edge_id: str = ""
    edge_name: str
    customer_id: str = ""
    site: str = ""
    area: str = ""
    equipment: str = ""
    status: str = "inactive"
    metadata: dict[str, Any] = Field(default_factory=dict)


class LicenseUpsertRequest(BaseModel):
    license_id: str = ""
    customer_id: str = ""
    plan_code: str = "standard"
    status: str = "active"
    start_utc: str = ""
    end_utc: str = ""
    max_edges: int = 3
    max_users: int = 10
    metadata: dict[str, Any] = Field(default_factory=dict)
    # 2026-08-22 (Phase G): the tier a customer bought. `seats` is what turns the
    # edge's named-seat enforcement ON; leaving it out keeps that edge on the
    # pre-seat behaviour, which is how every existing licence keeps working.
    package_key: str = ""
    seats: dict[str, Any] | None = None
    limits: dict[str, Any] | None = None


class LicenseModulesRequest(BaseModel):
    modules: list[dict[str, Any]] = Field(default_factory=list)


class UserUpsertRequest(BaseModel):
    customer_id: str = ""
    username: str
    password: str | None = None
    role: str = "viewer"
    status: str = "active"
    email: str = ""
    #: 2026-12-09, owner: a separate RECOVERY e-mail, the same as or
    #: different from the login e-mail. It is the address Supabase Auth
    #: holds, so codes and resets go there.
    recovery_email: str = ""
    mfa_enabled: bool = False
    modules: list[str] = Field(default_factory=list)
    permissions: dict[str, Any] = Field(default_factory=dict)
    # 2026-08-22 named licence seats. A field left absent (None) means "this
    # caller does not manage seats": every stored seat and access flag is left
    # exactly as it is, which is what keeps the pre-seat admin flows working.
    seats: list[str] | None = None
    view_ui: str | None = None


def _seat_apply(request, payload, assigned_tenant: str) -> None:
    """Normalise the requested seats, enforce the licence cap, and derive the
    legacy access flags. Raises HTTPException(409) when the licence is full."""
    from app.services import license_inspect as _li

    valid = set(_li.SEAT_PRODUCTS)
    seats = []
    for raw_seat in (payload.seats or []):
        key = str(raw_seat or "").strip().lower()
        if key and key in valid and key not in seats:
            seats.append(key)
    view_ui = str(payload.view_ui or "").strip().lower()
    if view_ui not in ("lite", "app_readonly"):
        view_ui = "app_readonly"      # default per plan decision 3

    # Cap check — only when the portal issued real seat counts. A licence that
    # predates seats keeps the old concurrent-session model untouched.
    if _li.seats_are_explicit():
        try:
            from app.services import seats as _seats
            from app.state import auth_store as _as
            # Census spans BOTH user stores (AuthStore + cp_users); counting one
            # of them would under-count and leak the cap.
            assigned = _seats.census()
            existing = (_as.get_user(payload.username) or {})
            held = _seats.seats_of_user(existing)
        except Exception:
            assigned, held = {}, []
        for seat in seats:
            if seat in held:
                continue                      # already counted for this user
            licensed = int(_li.seat_limit(seat) or 0)
            if licensed <= 0:
                continue                      # 0 = unlimited, same as limits
            if int(assigned.get(seat, 0)) >= licensed:
                label = _li.SEAT_LABELS.get(seat, seat)
                raise HTTPException(
                    status_code=409,
                    detail=(f"All {licensed} {label} seat(s) in this licence are "
                            f"assigned. Free a seat from another user, or add seats "
                            f"to the licence in the portal."),
                )

    perms = dict(payload.permissions or {})
    perms["seats"] = seats
    perms["view_ui"] = view_ui
    # Derived, never authoritative: these are what the static surface guard reads.
    perms["access_full"] = "studio" in seats
    perms["access_client"] = ("view_lan" in seats) and view_ui != "lite"
    perms["access_lite"] = ("view_lan" in seats) and view_ui == "lite"
    payload.permissions = perms


def _seat_preserve(payload) -> None:
    """Carry an existing seat assignment through a save that does not manage
    seats. Without this, any older admin flow that posts a user with an empty
    `permissions` dict would silently strip the person's licensed access."""
    try:
        from app.services import seats as _seats
        from app.state import auth_store as _as
    except Exception:
        return
    stored = {}
    try:
        stored = _as.get_user(payload.username) or {}
    except Exception:
        stored = {}
    if not stored:
        try:
            rows = control_plane_store.list_users(tenant_id=_seats._current_tenant()) or []
            stored = next((r for r in rows
                           if str(r.get("username") or "").lower() == str(payload.username or "").lower()), {})
        except Exception:
            stored = {}
    held = _seats.seats_of_user(stored)
    if not held:
        return
    perms = dict(payload.permissions or {})
    perms.setdefault("seats", held)
    perms.setdefault("view_ui", _seats.view_ui_of_user(stored))
    stored_perms = stored.get("permissions") if isinstance(stored.get("permissions"), dict) else {}
    for flag in ("access_full", "access_client", "access_lite"):
        if flag not in perms and flag in stored_perms:
            perms[flag] = stored_perms[flag]
    payload.permissions = perms


@router.get("/permission-catalog")
def permission_catalog_endpoint(request: Request) -> dict:
    """Licence module -> feature -> per-user permission -> pages.

    The Users and Access Control page renders itself from this, so a licence
    module can no longer exist without a way to grant it (2026-08-22: 17 of 34
    modules had no per-user control at all)."""
    from app.services import permission_catalog as _pc
    return _pc.catalog()


@router.get("/license/seats")
def license_seats(request: Request) -> dict:
    """Seat ledger for the Users and Access Control page: what the licence
    grants, what is assigned and what is left. /api/control-plane/* is
    admin-only via access_policy.ADMIN_ONLY_PREFIXES."""
    from app.services import seats as _seats
    return _seats.ledger()


class UserAccessEmailRequest(BaseModel):
    username: str
    temp_password: str = ""          # optional; included in the message when set
    send: bool = True                # False = render only ("Copy invitation")


def _access_invitation(username: str, temp_password: str = "") -> dict:
    """Render the access invitation for a user from their seats + the live
    Remote Access URLs. Returns {to, subject, text, urls, seats, warnings}."""
    from app.services import seats as _seats
    from app.services import lan_socket as _lan

    record = {}
    try:
        from app.state import auth_store as _as
        record = _as.get_user(username) or {}
    except Exception:
        record = {}
    if not record:
        try:
            from app.tenant import normalize_tenant_id, get_current_tenant
            rows = control_plane_store.list_users(
                tenant_id=normalize_tenant_id(get_current_tenant())) or []
            record = next((r for r in rows
                           if str(r.get("username") or "").lower() == username.lower()), {})
        except Exception:
            record = {}

    held = _seats.seats_of_user(record)
    view_ui = _seats.view_ui_of_user(record)
    email_to = str(record.get("email") or "").strip()
    warnings = []
    if not email_to:
        warnings.append("This user has no e-mail address, so the invitation cannot be sent.")
    if not held:
        warnings.append("This user holds no licence seat, so there is nothing to give access to.")

    # Live URLs from the Remote Access service; hostname form first because it
    # keeps working when DHCP moves the machine.
    host_urls, ip_urls, https_on = [], [], False
    try:
        running = _lan.is_running()
        http_port, https_port = _lan.current_port(), _lan.current_https_port()
        https_on = bool(https_port)
        import socket as _socket
        hostname = _socket.gethostname()
        addrs = []
        try:
            addrs = [ai[4][0] for ai in _socket.getaddrinfo(hostname, None, _socket.AF_INET)]
        except Exception:
            addrs = []
        def _mk(base_host, port, scheme, path):
            return f"{scheme}://{base_host}:{port}{path}"
        if running:
            for seat in held:
                if seat == "studio":
                    path = "/trustnode/full/"
                elif seat == "view_lan":
                    path = "/trustnode/lite/" if view_ui == "lite" else "/trustnode/client/"
                else:
                    continue
                if https_port:
                    host_urls.append(_mk(hostname, https_port, "https", path))
                    ip_urls += [_mk(a, https_port, "https", path) for a in addrs[:2]]
                if http_port:
                    host_urls.append(_mk(hostname, http_port, "http", path))
                    ip_urls += [_mk(a, http_port, "http", path) for a in addrs[:2]]
        elif any(x in held for x in ("studio", "view_lan")):
            warnings.append("Remote Access is currently OFF, so no LAN address can be offered yet.")
    except Exception as exc:
        warnings.append(f"Could not read the Remote Access URLs: {exc}")

    cloud_url = ""
    if "cloud_view" in held:
        try:
            bootstrap = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
            st = bootstrap.get("app_settings") or {}
            cloud_url = str(st.get("tenant_web_client_url") or st.get("cloud_url") or "").strip()
        except Exception:
            cloud_url = ""
        if not cloud_url:
            warnings.append("No cloud portal URL is configured for Cloud View.")

    from app.services import license_inspect as _li
    lines = [
        f"Hello {record.get('username') or username},",
        "",
        "You have been given access to TrustNode. Your licence covers:",
    ]
    for seat in held:
        lines.append(f"  - {_li.SEAT_LABELS.get(seat, seat)}")
    lines.append("")
    lines.append(f"Sign in with your e-mail address: {email_to or '(no e-mail set)'}")
    if temp_password:
        lines += [f"Temporary password: {temp_password}",
                  "You will be asked to choose your own password at first sign-in."]
    if host_urls or ip_urls:
        lines += ["", "On the plant network, open:"]
        lines += [f"  {u}" for u in host_urls]
        if ip_urls:
            lines += ["", "If the name does not resolve on your device, use:"]
            lines += [f"  {u}" for u in dict.fromkeys(ip_urls)]
        if https_on:
            lines += ["", "The https address uses this site's own certificate; your browser "
                          "may warn once until it is installed."]
    if cloud_url:
        lines += ["", f"Over the internet (Cloud View): {cloud_url}"]
    text = "\n".join(lines)
    return {
        "to": email_to,
        "subject": "Your TrustNode access",
        "text": text,
        "urls": {"lan": list(dict.fromkeys(host_urls + ip_urls)), "cloud": cloud_url},
        "seats": held,
        "view_ui": view_ui,
        "warnings": warnings,
    }


@router.post("/users/access-email")
def send_user_access_email(payload: UserAccessEmailRequest, request: Request) -> dict:
    """Render (and optionally send) a user's access invitation.

    The rendered text comes back either way, so an admin on a site without
    e-mail configured can copy it into their own mail client."""
    username = str(payload.username or "").strip()
    if not username:
        raise HTTPException(status_code=400, detail="username is required")
    invite = _access_invitation(username, str(payload.temp_password or ""))
    sent, error = False, ""
    if payload.send and invite["to"] and not invite["warnings"][:1]:
        try:
            from app.routers.notifications import EmailRequest, send_email_request
            bootstrap = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
            settings_doc = (bootstrap.get("app_settings") or {}).get("email") or {}
            if not settings_doc:
                settings_doc = bootstrap.get("email_settings") or {}
            req = EmailRequest(
                transport=str(settings_doc.get("transport") or "smtp"),
                smtp=settings_doc.get("smtp") or settings_doc,
                php_mail=settings_doc.get("php_mail"),
                to=[invite["to"]],
                subject=invite["subject"],
                text_body=invite["text"],
            )
            result = send_email_request(req)
            sent = bool(getattr(result, "ok", False))
            error = str(getattr(result, "error", "") or "")
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
    _audit(request, tenant_id="", action="user.access_email", outcome="ok" if sent else "rendered",
           details={"username": username, "sent": sent, "seats": invite["seats"]})
    return {"ok": True, "sent": sent, "error": error, **invite}


class UserSetPasswordRequest(BaseModel):
    password: str
    must_change: bool = False


class UserTempPasswordRequest(BaseModel):
    """Empty body — admin clicks the button; backend rolls the password
    and returns it. Pydantic still wants a model so we keep one here."""
    length: int = 14


class ActivationCodeIssueRequest(BaseModel):
    customer_id: str
    edge_id: str
    license_id: str
    edge_name: str = ""
    ttl_minutes: int = 30
    metadata: dict[str, Any] = Field(default_factory=dict)


class ActivationCodeApplyRequest(BaseModel):
    activation_code: str
    edge_id: str
    edge_name: str = ""
    site: str = ""
    area: str = ""
    equipment: str = ""
    admin_username: str = "admin"
    admin_password: str = ""


class ActivationCodeUpdateRequest(BaseModel):
    status: str = ""
    expires_utc: str = ""


class EdgeRegisterRequest(BaseModel):
    activation_code: str
    edge_id: str = ""
    edge_name: str = ""
    site: str = ""
    area: str = ""
    equipment: str = ""
    admin_username: str = "admin"
    admin_password: str = ""


class EdgeLocalFinalizeRequest(BaseModel):
    tenant_id: str
    edge_id: str
    # 2026-10-20: these two were MISSING while edge_link_local_finalize read
    # them on its first statement, so every call died with
    #   400 "init: 'EdgeLocalFinalizeRequest' object has no attribute
    #        'admin_username'"
    # - the AttributeError caught by the step-tracking try. Activation could
    # not complete and the administrator the portal promised was never
    # created, which is the 2026-08-25 report ("activation reported success,
    # the admin did not exist, no way back in") returning.
    #
    # It stayed invisible because the onboarding test in the gate exercises
    # the STORE, not this endpoint, and test_activation_creates_admin.py -
    # which does drive it - was in neither the gate nor CI. It is in the gate
    # now.
    #
    # Defaults match the sibling activation models and what the endpoint
    # already falls back to, so an older caller that omits them is unchanged.
    admin_username: str = "admin"
    admin_password: str = ""
    # 2026-10-22: tenant-scoped credential minted by the cloud when the
    # activation code was applied. The edge stores it so cp_users_puller can
    # authenticate without the break-glass admin/admin the cloud refuses from
    # the network - the reason portal users never reached a customer edge.
    sync_token: str = ""
    edge_name: str = ""
    customer_id: str = ""
    license_id: str = ""
    license_status: str = "active"
    license_plan_code: str = "standard"
    license_start_utc: str = ""
    license_end_utc: str = ""
    license_max_edges: int = 0
    license_max_users: int = 0
    license_modules: list[dict[str, Any]] = Field(default_factory=list)
    # 2026-08-22 (Phase G): the tier the portal issued. Absent keeps this edge on
    # its pre-seat behaviour, so an activation against an older portal is unchanged.
    license_package_key: str = ""
    license_seats: dict[str, Any] | None = None
    license_limits: dict[str, Any] | None = None
    cloud_api_url: str = ""
    primary_domain: str = ""
    # 2026-07-15: deployment endpoints delivered via the activation code
    # ({cloud_api_url, supabase_url, ai_endpoint_url, web_client_url}). The edge
    # may forward these; finalize also resolves them from the store as a fallback.
    infrastructure: dict[str, str] = Field(default_factory=dict)


class ControlPlaneDatabaseRequest(BaseModel):
    """Where the control-plane (portal) database lives.

    2026-10-13: "the portal database can also be moved to a different
    database where the portal website would be pointed out (to be configured
    from the portal)". `password` blank on an update means "keep the stored
    one" - the portal never receives the password back, so a round-trip must
    not be able to erase it.
    """
    backend: str = "cloud"
    host: str = ""
    port: str = "5432"
    database: str = "postgres"
    username: str = ""
    password: str = ""
    sslmode: str = "require"
    keep_password: bool = True
    admin_username: str = "admin"
    admin_password: str = ""


class PasswordResetIssueRequest(BaseModel):
    username: str
    ttl_minutes: int = 15


class PasswordResetApplyRequest(BaseModel):
    username: str
    reset_token: str
    new_password: str


class PasswordResetPublicIssueRequest(BaseModel):
    username: str
    tenant_id: str = ""
    ttl_minutes: int = 15


class PasswordResetPublicApplyRequest(BaseModel):
    username: str
    tenant_id: str = ""
    reset_token: str
    new_password: str


class CustomerBundleProvisionRequest(BaseModel):
    tenant_id: str
    tenant_name: str
    primary_domain: str
    timezone: str = "Europe/Dublin"
    customer_id: str
    company_name: str
    contact_email: str = ""
    admin_username: str = "admin"
    admin_password: str
    license_id: str = ""
    plan_code: str = "standard"
    max_edges: int = 5
    max_users: int = 25
    modules: list[dict[str, Any]] = Field(default_factory=list)


def _require_auth_payload(request: Request) -> dict[str, Any]:
    payload = getattr(request.state, "user_payload", {}) or {}
    if not payload:
        raise HTTPException(status_code=401, detail="Authentication required")
    return payload


def _is_admin(payload: dict[str, Any]) -> bool:
    return str(payload.get("role") or "").strip().lower() == "admin"


def _is_global_admin(payload: dict[str, Any]) -> bool:
    return _is_admin(payload) and normalize_tenant_id(str(payload.get("tenant_id") or "default")) == "default"


def _scoped_tenant(request: Request, tenant_id: str | None, *, require_admin_write: bool = False) -> str:
    payload = _require_auth_payload(request)
    token_tenant = normalize_tenant_id(str(payload.get("tenant_id") or get_current_tenant()))
    requested = normalize_tenant_id(tenant_id or token_tenant)
    if requested != token_tenant and not _is_global_admin(payload):
        raise HTTPException(status_code=403, detail="Cross-tenant access denied")
    if require_admin_write and not _is_admin(payload):
        raise HTTPException(status_code=403, detail="Admin role required")
    return requested


def _audit(
    request: Request,
    *,
    tenant_id: str,
    action: str,
    outcome: str,
    details: dict[str, Any] | None = None,
) -> None:
    payload = getattr(request.state, "user_payload", {}) or {}
    try:
        control_plane_store.audit(
            actor_type="user",
            actor_id=str(payload.get("sub") or "unknown"),
            tenant_id=tenant_id,
            action=action,
            outcome=outcome,
            correlation_id=request.headers.get("X-Correlation-Id", "") or request.headers.get("X-Request-Id", "") or "-",
            details=details or {},
        )
    except Exception:
        # Never let audit logging failures break primary portal/activation flows.
        return


@router.get("/modules")
def list_module_catalog(request: Request) -> dict[str, Any]:
    _require_auth_payload(request)
    return {"ok": True, "modules": control_plane_store.module_catalog()}


# --- AI Endpoint (TrustNode Intelligence module config) -----------------
# Global config the portal pushes into every license bundle whose holder
# has `trustnode_intelligence` enabled. Stored in app_settings (existing
# storage; no new schema). Read-only for any authenticated portal user;
# write requires global admin (same gate as /modules edits).
_AI_ENDPOINT_KEY = "ai_endpoint_config"
_AI_ENDPOINT_DEFAULTS: dict[str, Any] = {
    "endpoint_url": "",
    "model": "qwen2.5:7b-instruct",
    "auth_token": "",
    "rate_limits": {"queries_per_day": 500, "max_tokens_per_query": 2048},
    "features": {"insights": True, "email_schedule": True},
    "allowed_tools": ["read_only"],
}


def _load_ai_endpoint_config() -> dict[str, Any]:
    try:
        bs = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
        s = bs.get("app_settings") if isinstance(bs.get("app_settings"), dict) else {}
        cfg = s.get(_AI_ENDPOINT_KEY) if isinstance(s, dict) else None
        if isinstance(cfg, dict) and cfg:
            out = dict(_AI_ENDPOINT_DEFAULTS)
            # Shallow-merge so missing keys fall back to defaults but
            # nested dicts (rate_limits, features) replace cleanly.
            out.update(cfg)
            return out
    except Exception:
        pass
    return dict(_AI_ENDPOINT_DEFAULTS)


class AIEndpointConfigRequest(BaseModel):
    endpoint_url: str = ""
    model: str = "qwen2.5:7b-instruct"
    auth_token: str = ""
    rate_limits: dict[str, int] = Field(default_factory=lambda: {"queries_per_day": 500, "max_tokens_per_query": 2048})
    features: dict[str, bool] = Field(default_factory=lambda: {"insights": True, "email_schedule": True})
    allowed_tools: list[str] = Field(default_factory=lambda: ["read_only"])


class InfrastructureEndpointsRequest(BaseModel):
    # Developer-admin deployment endpoints (2026-07-15). Open object; the edge
    # understands cloud_api_url / supabase_url / ai_endpoint_url / web_client_url.
    # tenant_id blank/'__global__' = deployment-wide default; a real tenant_id
    # sets a per-tenant override. These flow into activation codes so the edge
    # self-configures without any hardcoded URL or operator input.
    endpoints: dict[str, str] = Field(default_factory=dict)
    tenant_id: str = ""


@router.get("/ai-endpoint")
def get_ai_endpoint_config(request: Request) -> dict[str, Any]:
    _require_auth_payload(request)
    return {"ok": True, "config": _load_ai_endpoint_config()}


@router.get("/edge-link/ai-endpoint")
def get_ai_endpoint_for_edge(request: Request, edge_id: str = "") -> dict[str, Any]:
    """Public: return the AI Endpoint config for an edge that has the
    trustnode_intelligence module enabled on its license.

    Why public: the customer's Edge process doesn't have a Supabase JWT
    (it authenticates users against its own local AuthStore, whose tokens
    are signed with a different key than the VPS uses). Making this
    endpoint public — but strictly gated on "this edge_id has an active
    license with trustnode_intelligence enabled" — lets the Edge pull the
    AI config the portal-admin saved centrally, without forcing every
    Edge to embed a VPS credential.

    Safety: (1) no data can be READ or MUTATED — only the AI config the
    admin explicitly configured in the portal is returned. (2) The response
    is empty when the edge is unknown or the module isn't licensed. (3) The
    auth_token is a customer-provided OpenAI key the admin wants pushed
    to their own edges anyway; this route only exposes it to edges the
    admin already licensed.
    """
    eid = str(edge_id or "").strip()
    if not eid:
        return {"ok": False, "reason": "edge_id_required"}
    try:
        check = control_plane_store.check_edge_license(tenant_id="", edge_id=eid)
    except Exception:
        return {"ok": False, "reason": "check_failed"}
    if not bool(check.get("ok")):
        return {"ok": False, "reason": str(check.get("reason") or "not_ok")}
    lic = check.get("license") or {}
    modules = lic.get("modules") or []
    enabled_keys = {
        str(m.get("module_key") or "").strip().lower()
        for m in modules if isinstance(m, dict) and m.get("enabled") is not False
    }
    if "trustnode_intelligence" not in enabled_keys:
        return {"ok": False, "reason": "module_not_licensed"}
    return {"ok": True, "config": _load_ai_endpoint_config()}


@router.put("/ai-endpoint")
def put_ai_endpoint_config(payload: AIEndpointConfigRequest, request: Request) -> dict[str, Any]:
    user_payload = _require_auth_payload(request)
    if not _is_global_admin(user_payload):
        raise HTTPException(status_code=403, detail="Global admin required")
    try:
        bs = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
        s = dict(bs.get("app_settings") or {})
        s[_AI_ENDPOINT_KEY] = payload.model_dump()
        app_store.upsert_domain("app_settings", s, actor="ai_endpoint_config")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"save_failed: {type(exc).__name__}: {exc}")
    _audit(
        request,
        tenant_id="default",
        action="ai_endpoint.set",
        outcome="ok",
        details={"model": payload.model, "url_set": bool(payload.endpoint_url)},
    )
    return {"ok": True, "config": _load_ai_endpoint_config()}


@router.get("/infrastructure-endpoints")
def get_infrastructure_endpoints(request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    """Developer-admin: read the deployment endpoints. Returns the global
    default row, the requested tenant row (if any), and the effective resolved
    endpoints (tenant merged over global)."""
    payload = _require_auth_payload(request)
    if not _is_global_admin(payload):
        raise HTTPException(status_code=403, detail="Global admin required")
    tid = str(tenant_id or "").strip() or None
    return {
        "ok": True,
        "keys": list(control_plane_store.INFRA_KEYS),
        "global": (control_plane_store.get_infrastructure_config() or {}).get("endpoints") or {},
        "tenant": ((control_plane_store.get_infrastructure_config(tenant_id=tid) or {}).get("endpoints") or {}) if tid else {},
        "resolved": control_plane_store.resolve_infrastructure_endpoints(tenant_id=tid),
    }


@router.put("/infrastructure-endpoints")
def put_infrastructure_endpoints(payload: InfrastructureEndpointsRequest, request: Request) -> dict[str, Any]:
    """Developer-admin: set the deployment endpoints (global default, or a
    per-tenant override when tenant_id is provided). This is the single source
    of truth for where the deployment's services live — re-hosting is a one-row
    edit here; the values reach edges via activation codes."""
    user_payload = _require_auth_payload(request)
    if not _is_global_admin(user_payload):
        raise HTTPException(status_code=403, detail="Global admin required")
    actor = str(user_payload.get("sub") or user_payload.get("username") or "admin")
    tid = str(payload.tenant_id or "").strip() or None
    try:
        saved = control_plane_store.set_infrastructure_config(
            endpoints=dict(payload.endpoints or {}), tenant_id=tid, updated_by=actor,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"save_failed: {exc}") from exc
    _audit(
        request,
        tenant_id=tid or "__global__",
        action="infrastructure_endpoints.set",
        outcome="ok",
        details={"scope": tid or "__global__", "keys": sorted((payload.endpoints or {}).keys())},
    )
    return {"ok": True, "config": saved, "resolved": control_plane_store.resolve_infrastructure_endpoints(tenant_id=tid)}


@router.get("/database")
def get_control_plane_database(request: Request) -> dict[str, Any]:
    """Developer-admin: where the portal's own database currently points.

    Never returns the password - only whether one is set. `source` says
    whether the live value came from the saved setting or the environment,
    which is the question an operator actually has when the portal looks
    like it is talking to the wrong database.
    """
    payload = _require_auth_payload(request)
    if not _is_global_admin(payload):
        raise HTTPException(status_code=403, detail="Global admin required")
    from app.services import control_plane_target
    return {"ok": True, "target": control_plane_target.describe()}


@router.post("/database/test")
def test_control_plane_database(payload: ControlPlaneDatabaseRequest,
                                request: Request) -> dict[str, Any]:
    """Developer-admin: try a candidate target WITHOUT saving it.

    This is what makes moving the portal database a safe operation: the
    operator finds out that the host is wrong, or that the database has no
    cp_* tables yet, before the portal is pointed at it.
    """
    user_payload = _require_auth_payload(request)
    if not _is_global_admin(user_payload):
        raise HTTPException(status_code=403, detail="Global admin required")
    from app.services import control_plane_target
    cfg = payload.model_dump()
    if payload.keep_password and not str(payload.password or "").strip():
        cfg["password"] = control_plane_target.db_settings().get("password") or ""
    return {"ok": True, "result": control_plane_target.test_connection(cfg)}


@router.put("/database")
def put_control_plane_database(payload: ControlPlaneDatabaseRequest,
                               request: Request) -> dict[str, Any]:
    """Developer-admin: point the portal at a different database.

    The candidate is TESTED first and refused if it cannot be reached - a
    saved target that does not work would take the portal down on the next
    restart, and the operator would have to go to the shell to undo it.
    """
    user_payload = _require_auth_payload(request)
    if not _is_global_admin(user_payload):
        raise HTTPException(status_code=403, detail="Global admin required")
    actor = str(user_payload.get("sub") or user_payload.get("username") or "admin")
    from app.services import control_plane_target
    cfg = payload.model_dump()
    if payload.keep_password and not str(payload.password or "").strip():
        cfg["password"] = control_plane_target.db_settings().get("password") or ""
    probe = control_plane_target.test_connection(cfg)
    if not probe.get("ok"):
        raise HTTPException(
            status_code=400,
            detail="connection_failed: %s" % str(probe.get("error") or "unknown"))
    try:
        saved = control_plane_target.save(cfg, actor=actor)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail="save_failed: %s" % exc) from exc
    _audit(request, tenant_id="__global__", action="control_plane_database.set",
           outcome="ok",
           details={"backend": saved.get("backend"), "host": saved.get("host"),
                    "database": saved.get("database")})
    return {"ok": True, "target": saved, "test": probe,
            "restart_required": True}


@router.delete("/database")
def clear_control_plane_database(request: Request) -> dict[str, Any]:
    """Developer-admin: forget the saved target and fall back to the
    environment. The undo for the endpoint above."""
    user_payload = _require_auth_payload(request)
    if not _is_global_admin(user_payload):
        raise HTTPException(status_code=403, detail="Global admin required")
    from app.services import control_plane_target
    target = control_plane_target.clear()
    _audit(request, tenant_id="__global__", action="control_plane_database.clear",
           outcome="ok", details={})
    return {"ok": True, "target": target, "restart_required": True}


@router.get("/tenants")
def list_tenants(request: Request, include_suspended: bool = True) -> dict[str, Any]:
    payload = _require_auth_payload(request)
    if not _is_global_admin(payload):
        raise HTTPException(status_code=403, detail="Global admin required")
    return {"ok": True, "rows": control_plane_store.list_tenants(include_suspended=include_suspended)}


@router.post("/tenants")
def upsert_tenant(payload: TenantUpsertRequest, request: Request) -> dict[str, Any]:
    user_payload = _require_auth_payload(request)
    if not _is_global_admin(user_payload):
        raise HTTPException(status_code=403, detail="Global admin required")
    row = control_plane_store.upsert_tenant(
        tenant_id=payload.tenant_id,
        name=payload.name,
        status=payload.status,
        primary_domain=payload.primary_domain,
        timezone_name=payload.timezone,
        metadata=payload.metadata,
    )
    _audit(
        request,
        tenant_id=normalize_tenant_id(payload.tenant_id),
        action="tenant.upsert",
        outcome="ok",
        details={"tenant_id": payload.tenant_id},
    )
    return {"ok": True, "row": row}


def _master_wants_all_tenants(request: Request, tenant_id: str | None) -> bool:
    """True when the caller is the master admin (role=admin AND
    tenant_id=default in their JWT) AND they're asking for either the
    explicit `__all__` sentinel or filtering by `default`. The portal's
    Customers/Edges/Licenses pages have always sent
    `?tenant_id=default`, which used to return only master's own rows;
    after per-customer tenancy that filter hides every customer-scoped
    row, so the page came up empty. Treat it as cross-tenant for the
    master."""
    requested = str(tenant_id or "").strip().lower()
    if requested in ("__all__", "*"):
        try:
            payload = _require_auth_payload(request)
            return _is_global_admin(payload)
        except Exception:
            return False
    if requested in ("", "default"):
        try:
            payload = _require_auth_payload(request)
            return _is_global_admin(payload)
        except Exception:
            return False
    return False


@router.get("/customers")
def list_customers(request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    if _master_wants_all_tenants(request, tenant_id):
        rows = control_plane_store.list_customers(all_tenants=True)
        return {"ok": True, "tenant_id": "__all__", "rows": rows}
    tid = _scoped_tenant(request, tenant_id)
    return {"ok": True, "tenant_id": tid, "rows": control_plane_store.list_customers(tenant_id=tid)}


def _customer_tenant_id(customer_id: str) -> str:
    """Resolve the per-customer tenant slug.

    Rules (refined 2026-05-18 after seeing live data):

      1. If the customer has an EXISTING tenant_id that's NOT 'default'
         (e.g. 'customer_a', 'tenant-cust-x'), honour it. This preserves
         compatibility with the customers you created before per-customer
         tenancy was enforced ('customer_a' etc.).

      2. If the customer is on tenant_id='default' or doesn't exist yet,
         GENERATE 'tenant-<customer_id>'. 'default' is the master admin's
         own tenant; no customer-scoped resource may live on it, otherwise
         that customer's Lite users would see every other 'default' row.

      3. If customer_id itself is empty, raise — the caller (POST /customers)
         must auto-generate it BEFORE calling here, since the tenant slug
         needs the id baked in.
    """
    cid = str(customer_id or "").strip()
    if not cid:
        raise HTTPException(status_code=400, detail="customer_id is required for tenant assignment")
    # 1) Existing customer with a real per-customer tenant: honour it.
    try:
        existing_tenant = (control_plane_store.get_customer_tenant_id(customer_id=cid) or "").strip()
    except Exception:
        existing_tenant = ""
    if existing_tenant and existing_tenant.lower() != "default":
        return existing_tenant
    # 2) New customer OR customer stuck on 'default': always generate.
    return f"tenant-{cid}"


@router.post("/customers")
def upsert_customer(payload: CustomerUpsertRequest, request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    # Authorize against the *caller's* tenant (master admin's `default` for
    # cross-tenant creates), then assign the *customer's* per-customer
    # tenant. Each customer gets their own tenant — that's what makes the
    # existing Lite RLS isolate them from each other.
    _scoped_tenant(request, tenant_id, require_admin_write=True)
    # 2026-10-20, decided: "the company when created in the portal need a
    # email ... when users doesn't have email registered the recovery should
    # go to the company email registered."
    #
    # So this address is not decoration - it is the last way back into an
    # account whose owner never registered one. Required on CREATE only: an
    # existing customer is not blocked from being edited for an address it
    # never had, which would make the field impossible to fill in.
    _email = str(payload.contact_email or "").strip()
    _is_new = not _existing_customer(tenant_id, str(payload.customer_id or ""))
    if _is_new and not recovery_codes.is_deliverable(_email):
        raise HTTPException(
            status_code=400,
            detail="A company email is required - it is where account "
                   "recovery goes for users who have none of their own.")
    # Auto-generate a customer_id when the portal sends an empty one.
    # control_plane_store.upsert_customer falls back to 'cust-<8hex>' if
    # we don't supply one, but _customer_tenant_id below needs the id
    # before the store assigns it, so we mint it here ourselves.
    if not str(payload.customer_id or "").strip():
        import secrets as _secrets
        payload.customer_id = f"cust-{_secrets.token_hex(4)}"
    assigned_tenant = _customer_tenant_id(payload.customer_id)
    # Ensure the per-customer tenant exists before inserting the customer
    # row (cp_customers.tenant_id has a foreign key to cp_tenants).
    try:
        control_plane_store.upsert_tenant(
            tenant_id=assigned_tenant,
            name=payload.company_name or payload.customer_id,
            status="active",
            primary_domain="",
            timezone_name="UTC",
            metadata={"source": "per_customer_auto", "customer_id": payload.customer_id},
        )
    except Exception as exc:
        # If tenant creation fails for any reason, surface it rather than
        # silently dropping the customer onto 'default' (which would
        # reopen the cross-tenant leak).
        raise HTTPException(status_code=500, detail=f"failed to provision per-customer tenant: {exc}") from exc
    row = control_plane_store.upsert_customer(
        tenant_id=assigned_tenant,
        customer_id=payload.customer_id,
        company_name=payload.company_name,
        contact_email=payload.contact_email,
        status=payload.status,
        metadata=payload.metadata,
    )
    _audit(
        request,
        tenant_id=assigned_tenant,
        action="customer.upsert",
        outcome="ok",
        details={"customer_id": row.get("customer_id", ""), "assigned_tenant": assigned_tenant},
    )
    return {"ok": True, "tenant_id": assigned_tenant, "row": row}


@router.delete("/customers/{customer_id}")
def delete_customer(request: Request, customer_id: str, tenant_id: str | None = None) -> dict[str, Any]:
    tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    try:
        deleted = control_plane_store.delete_customer(tenant_id=tid, customer_id=customer_id)
    except Exception as exc:
        _audit(request, tenant_id=tid, action="customer.delete", outcome="error", details={"customer_id": customer_id, "error": str(exc)})
        raise HTTPException(status_code=409, detail=f"customer_delete_blocked:{exc}") from exc
    if not deleted:
        _audit(request, tenant_id=tid, action="customer.delete", outcome="not_found", details={"customer_id": customer_id})
        raise HTTPException(status_code=404, detail="customer_not_found")
    _audit(request, tenant_id=tid, action="customer.delete", outcome="ok", details={"customer_id": customer_id})
    return {"ok": True, "tenant_id": tid, "customer_id": customer_id}

@router.post("/customers/{customer_id}/delete")
def delete_customer_post(request: Request, customer_id: str, tenant_id: str | None = None) -> dict[str, Any]:
    return delete_customer(request=request, customer_id=customer_id, tenant_id=tenant_id)


@router.get("/edges")
def list_edges(request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    if _master_wants_all_tenants(request, tenant_id):
        rows = control_plane_store.list_edges(all_tenants=True)
        return {"ok": True, "tenant_id": "__all__", "rows": rows}
    tid = _scoped_tenant(request, tenant_id)
    return {"ok": True, "tenant_id": tid, "rows": control_plane_store.list_edges(tenant_id=tid)}


@router.post("/edges")
def upsert_edge(payload: EdgeUpsertRequest, request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    # Authorize against the caller's tenant, then put the edge on its
    # owning customer's tenant. If no customer_id is supplied, fall back
    # to the caller's tenant (master may create unowned edges; tenant
    # users without a customer is undefined and rejected upstream).
    caller_tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    assigned_tenant = (
        _customer_tenant_id(payload.customer_id) if str(payload.customer_id or "").strip() else caller_tid
    )
    row = control_plane_store.upsert_edge(
        tenant_id=assigned_tenant,
        edge_id=payload.edge_id,
        edge_name=payload.edge_name,
        customer_id=payload.customer_id,
        site=payload.site,
        area=payload.area,
        equipment=payload.equipment,
        status=payload.status,
        metadata=payload.metadata,
    )
    _audit(
        request,
        tenant_id=assigned_tenant,
        action="edge.upsert",
        outcome="ok",
        details={"edge_id": row.get("edge_id", ""), "assigned_tenant": assigned_tenant},
    )
    return {"ok": True, "tenant_id": assigned_tenant, "row": row}


@router.delete("/edges/{edge_id}")
def delete_edge(request: Request, edge_id: str, tenant_id: str | None = None) -> dict[str, Any]:
    tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    deleted = control_plane_store.delete_edge(tenant_id=tid, edge_id=edge_id)
    if not deleted:
        _audit(request, tenant_id=tid, action="edge.delete", outcome="not_found", details={"edge_id": edge_id})
        raise HTTPException(status_code=404, detail="edge_not_found")
    _audit(request, tenant_id=tid, action="edge.delete", outcome="ok", details={"edge_id": edge_id})
    return {"ok": True, "tenant_id": tid, "edge_id": edge_id}

@router.post("/edges/{edge_id}/delete")
def delete_edge_post(request: Request, edge_id: str, tenant_id: str | None = None) -> dict[str, Any]:
    return delete_edge(request=request, edge_id=edge_id, tenant_id=tenant_id)


# ---------------------------------------------------------------------------
# Per-edge read-only Client View share links
# ---------------------------------------------------------------------------
#
# A "client view link" is a long random URL token that lets anyone (without
# logging in) open a read-only Lite view of a single edge. Created by master
# / portal admins so they can share live monitoring with customers, partners
# and field engineers who shouldn't get a full account.
#
# Lifecycle:
#   * `POST /edges/{edge_id}/view-link`   — create-or-return active token.
#   * `POST /edges/{edge_id}/view-link/rotate` — revoke current + mint new.
#   * `DELETE /edges/{edge_id}/view-link` — revoke (no new token).
#   * `GET /edges/{edge_id}/view-link`    — fetch active token (or null).
#   * `GET /lite-view/resolve/{token}`    — PUBLIC. Resolves a token to
#     {tenant_id, customer_id, edge_id}; the Lite app uses this to scope
#     the read-only render. No JWT/auth required.

def _new_view_link_token() -> str:
    import secrets
    return secrets.token_urlsafe(24)


def _view_link_for_edge(tenant_id: str, edge_id: str) -> dict[str, Any] | None:
    """Return the active view-link row for an edge, or None."""
    try:
        rows = getattr(control_plane_store, "list_edge_view_links", None)
        if callable(rows):
            for row in rows(tenant_id=tenant_id, edge_id=edge_id) or []:
                if str(row.get("status") or "active") == "active":
                    return row
    except Exception:
        pass
    return None


@router.get("/edges/{edge_id}/view-link")
def get_edge_view_link(request: Request, edge_id: str, tenant_id: str | None = None) -> dict[str, Any]:
    tid = _scoped_tenant(request, tenant_id, require_admin_write=False)
    eid = str(edge_id or "").strip()
    if not eid:
        raise HTTPException(status_code=400, detail="edge_id_required")
    row = _view_link_for_edge(tid, eid)
    return {"ok": True, "tenant_id": tid, "edge_id": eid, "link": row}


@router.post("/edges/{edge_id}/view-link")
def create_edge_view_link(request: Request, edge_id: str, tenant_id: str | None = None) -> dict[str, Any]:
    """Create a view-link token for an edge. Idempotent — if an active
    token already exists we return it instead of minting a duplicate."""
    tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    eid = str(edge_id or "").strip()
    if not eid:
        raise HTTPException(status_code=400, detail="edge_id_required")
    existing = _view_link_for_edge(tid, eid)
    if existing:
        return {"ok": True, "tenant_id": tid, "edge_id": eid, "link": existing}
    # Resolve customer_id from the edge row so the link carries the right
    # scope. The Lite read-only view scopes its queries to this tenant.
    customer_id = ""
    try:
        for e in control_plane_store.list_edges(tenant_id=tid) or []:
            if str(e.get("edge_id") or "") == eid:
                customer_id = str(e.get("customer_id") or "")
                break
    except Exception:
        customer_id = ""
    payload = getattr(request.state, "user_payload", {}) or {}
    actor = str(payload.get("sub") or "admin")
    token = _new_view_link_token()
    row: dict[str, Any] = {
        "token": token,
        "tenant_id": tid,
        "customer_id": customer_id,
        "edge_id": eid,
        "status": "active",
        "created_by": actor,
    }
    try:
        if hasattr(control_plane_store, "upsert_edge_view_link"):
            control_plane_store.upsert_edge_view_link(**row)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"view_link_create_failed: {exc}") from exc
    _audit(request, tenant_id=tid, action="edge.view_link.create", outcome="ok",
           details={"edge_id": eid, "token_prefix": token[:8]})
    return {"ok": True, "tenant_id": tid, "edge_id": eid, "link": row}


@router.post("/edges/{edge_id}/view-link/rotate")
def rotate_edge_view_link(request: Request, edge_id: str, tenant_id: str | None = None) -> dict[str, Any]:
    """Revoke the current view-link (if any) and mint a fresh token."""
    tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    eid = str(edge_id or "").strip()
    if not eid:
        raise HTTPException(status_code=400, detail="edge_id_required")
    try:
        if hasattr(control_plane_store, "revoke_edge_view_links"):
            control_plane_store.revoke_edge_view_links(tenant_id=tid, edge_id=eid)
    except Exception:
        pass
    return create_edge_view_link(request=request, edge_id=eid, tenant_id=tid)


@router.delete("/edges/{edge_id}/view-link")
def revoke_edge_view_link(request: Request, edge_id: str, tenant_id: str | None = None) -> dict[str, Any]:
    tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    eid = str(edge_id or "").strip()
    if not eid:
        raise HTTPException(status_code=400, detail="edge_id_required")
    revoked = 0
    try:
        if hasattr(control_plane_store, "revoke_edge_view_links"):
            revoked = int(control_plane_store.revoke_edge_view_links(tenant_id=tid, edge_id=eid) or 0)
    except Exception:
        revoked = 0
    _audit(request, tenant_id=tid, action="edge.view_link.revoke", outcome="ok",
           details={"edge_id": eid, "revoked_count": revoked})
    return {"ok": True, "tenant_id": tid, "edge_id": eid, "revoked": revoked}


# ────────────────────────────────────────────────────────────────────
# Per-USER view-links (operator 2026-06-17). Same `cp_edge_view_links`
# table, but with `user_id` set. Lets the local admin generate one
# Lite token per user from the Users page, rotate/revoke individually
# without affecting other users or the edge-wide shareable link.
# All four endpoints are admin-only (require_admin_write=True).
#   POST   /edges/{edge_id}/users/{user_id}/view-link        — mint/return
#   POST   /edges/{edge_id}/users/{user_id}/view-link/rotate — revoke + mint
#   GET    /edges/{edge_id}/users/{user_id}/view-link        — fetch active
#   DELETE /edges/{edge_id}/users/{user_id}/view-link        — revoke
# ────────────────────────────────────────────────────────────────────

def _user_view_link_for(tenant_id: str, edge_id: str, user_id: str) -> dict[str, Any] | None:
    try:
        fn = getattr(control_plane_store, "list_edge_view_links_for_user", None)
        if callable(fn):
            rows = fn(tenant_id=tenant_id, edge_id=str(edge_id), user_id=str(user_id)) or []
            for row in rows:
                if str(row.get("status") or "active") == "active":
                    return row
    except Exception:
        pass
    return None


@router.get("/edges/{edge_id}/users/{user_id}/view-link")
def get_edge_user_view_link(request: Request, edge_id: str, user_id: str,
                            tenant_id: str | None = None) -> dict[str, Any]:
    tid = _scoped_tenant(request, tenant_id, require_admin_write=False)
    eid = str(edge_id or "").strip()
    uid = str(user_id or "").strip()
    if not eid or not uid:
        raise HTTPException(status_code=400, detail="edge_id_and_user_id_required")
    row = _user_view_link_for(tid, eid, uid)
    return {"ok": True, "tenant_id": tid, "edge_id": eid, "user_id": uid, "link": row}


@router.post("/edges/{edge_id}/users/{user_id}/view-link")
def create_edge_user_view_link(request: Request, edge_id: str, user_id: str,
                                tenant_id: str | None = None) -> dict[str, Any]:
    """Mint a per-user token. Idempotent — returns the active one if any."""
    tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    eid = str(edge_id or "").strip()
    uid = str(user_id or "").strip()
    if not eid or not uid:
        raise HTTPException(status_code=400, detail="edge_id_and_user_id_required")
    existing = _user_view_link_for(tid, eid, uid)
    if existing:
        return {"ok": True, "tenant_id": tid, "edge_id": eid, "user_id": uid, "link": existing}
    customer_id = ""
    try:
        for e in control_plane_store.list_edges(tenant_id=tid) or []:
            if str(e.get("edge_id") or "") == eid:
                customer_id = str(e.get("customer_id") or "")
                break
    except Exception:
        customer_id = ""
    payload = getattr(request.state, "user_payload", {}) or {}
    actor = str(payload.get("sub") or "admin")
    token = _new_view_link_token()
    try:
        if hasattr(control_plane_store, "upsert_edge_view_link"):
            control_plane_store.upsert_edge_view_link(
                token=token, tenant_id=tid, edge_id=eid,
                customer_id=customer_id, status="active",
                created_by=actor, user_id=uid,
            )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"user_view_link_create_failed: {exc}") from exc
    row = {
        "token": token, "tenant_id": tid, "customer_id": customer_id,
        "edge_id": eid, "user_id": uid, "status": "active", "created_by": actor,
    }
    _audit(request, tenant_id=tid, action="edge.user_view_link.create", outcome="ok",
           details={"edge_id": eid, "user_id": uid, "token_prefix": token[:8]})
    return {"ok": True, "tenant_id": tid, "edge_id": eid, "user_id": uid, "link": row}


@router.post("/edges/{edge_id}/users/{user_id}/view-link/rotate")
def rotate_edge_user_view_link(request: Request, edge_id: str, user_id: str,
                                tenant_id: str | None = None) -> dict[str, Any]:
    tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    eid = str(edge_id or "").strip()
    uid = str(user_id or "").strip()
    if not eid or not uid:
        raise HTTPException(status_code=400, detail="edge_id_and_user_id_required")
    try:
        fn = getattr(control_plane_store, "revoke_edge_view_links_for_user", None)
        if callable(fn):
            fn(tenant_id=tid, edge_id=eid, user_id=uid)
    except Exception:
        pass
    return create_edge_user_view_link(request=request, edge_id=eid, user_id=uid, tenant_id=tid)


@router.delete("/edges/{edge_id}/users/{user_id}/view-link")
def revoke_edge_user_view_link(request: Request, edge_id: str, user_id: str,
                                tenant_id: str | None = None) -> dict[str, Any]:
    tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    eid = str(edge_id or "").strip()
    uid = str(user_id or "").strip()
    if not eid or not uid:
        raise HTTPException(status_code=400, detail="edge_id_and_user_id_required")
    revoked = 0
    try:
        fn = getattr(control_plane_store, "revoke_edge_view_links_for_user", None)
        if callable(fn):
            revoked = int(fn(tenant_id=tid, edge_id=eid, user_id=uid) or 0)
    except Exception:
        revoked = 0
    _audit(request, tenant_id=tid, action="edge.user_view_link.revoke", outcome="ok",
           details={"edge_id": eid, "user_id": uid, "revoked_count": revoked})
    return {"ok": True, "tenant_id": tid, "edge_id": eid, "user_id": uid, "revoked": revoked}


# Public resolver — NO auth. Returns the scope a Lite share-link viewer is
# allowed to see. Defined outside the auth-protected router via a fresh
# APIRouter-less callable mounted at the FastAPI app root in main.py.
def resolve_edge_view_link_public(token: str) -> dict[str, Any]:
    t = str(token or "").strip()
    if not t:
        raise HTTPException(status_code=400, detail="token_required")
    row = None
    try:
        if hasattr(control_plane_store, "get_edge_view_link_by_token"):
            row = control_plane_store.get_edge_view_link_by_token(token=t)
    except Exception:
        row = None
    if not row or str(row.get("status") or "") != "active":
        raise HTTPException(status_code=404, detail="view_link_not_found")
    try:
        if hasattr(control_plane_store, "touch_edge_view_link"):
            control_plane_store.touch_edge_view_link(token=t)
    except Exception:
        pass
    return {
        "ok": True,
        "tenant_id": str(row.get("tenant_id") or ""),
        "customer_id": str(row.get("customer_id") or ""),
        "edge_id": str(row.get("edge_id") or ""),
    }


@router.post("/edges/heartbeat")
def heartbeat_edge(request: Request, edge_id: str, payload: dict[str, Any] | None = None, tenant_id: str | None = None) -> dict[str, Any]:
    # Heartbeat tolerates a cross-tenant lookup for master admin: edges
    # created on per-customer tenants (e.g. tenant-smoke-customer-XXXX)
    # still need to receive heartbeats sent with tenant_id=default by the
    # post-deploy smoke test. For non-master callers we keep the strict
    # tenant scoping.
    auth_payload = getattr(request.state, "user_payload", {}) or {}
    is_master = _is_global_admin(auth_payload)
    requested = _scoped_tenant(request, tenant_id)
    # Try the heartbeat with the requested tenant first
    row = control_plane_store.heartbeat_edge(tenant_id=requested, edge_id=edge_id, payload=payload or {})
    if not row and is_master:
        # Master: find the edge across tenants and retry
        try:
            all_edges = control_plane_store.list_edges(all_tenants=True)
            owner = next((r for r in all_edges if str(r.get("edge_id") or "") == str(edge_id or "")), None)
            if owner:
                actual_tid = normalize_tenant_id(str(owner.get("tenant_id") or "default"))
                row = control_plane_store.heartbeat_edge(tenant_id=actual_tid, edge_id=edge_id, payload=payload or {})
                if row:
                    _audit(request, tenant_id=actual_tid, action="edge.heartbeat", outcome="ok",
                           details={"edge_id": edge_id, "resolved_tenant": actual_tid})
                    return {"ok": True, "tenant_id": actual_tid, "row": row}
        except Exception:
            pass
    if not row:
        _audit(request, tenant_id=requested, action="edge.heartbeat", outcome="not_found", details={"edge_id": edge_id})
        raise HTTPException(status_code=404, detail="edge_not_found")
    _audit(request, tenant_id=requested, action="edge.heartbeat", outcome="ok", details={"edge_id": edge_id})
    return {"ok": True, "tenant_id": requested, "row": row}


@router.get("/licenses")
def list_licenses(request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    if _master_wants_all_tenants(request, tenant_id):
        rows = control_plane_store.list_licenses(all_tenants=True)
        return {"ok": True, "tenant_id": "__all__", "rows": rows}
    tid = _scoped_tenant(request, tenant_id)
    return {"ok": True, "tenant_id": tid, "rows": control_plane_store.list_licenses(tenant_id=tid)}


@router.post("/licenses")
def upsert_license(payload: LicenseUpsertRequest, request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    # Same pattern as customers/edges: authorize the caller, then put the
    # license on the customer's per-customer tenant.
    caller_tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    assigned_tenant = (
        _customer_tenant_id(payload.customer_id) if str(payload.customer_id or "").strip() else caller_tid
    )
    row = control_plane_store.upsert_license(
        tenant_id=assigned_tenant,
        license_id=payload.license_id,
        customer_id=payload.customer_id,
        plan_code=payload.plan_code,
        status=payload.status,
        start_utc=payload.start_utc,
        end_utc=payload.end_utc,
        max_edges=payload.max_edges,
        max_users=payload.max_users,
        metadata=payload.metadata,
        package_key=payload.package_key,
        seats=payload.seats,
        limits=payload.limits,
    )
    _audit(
        request,
        tenant_id=assigned_tenant,
        action="license.upsert",
        outcome="ok",
        details={"license_id": row.get("license_id", ""), "assigned_tenant": assigned_tenant},
    )
    return {"ok": True, "tenant_id": assigned_tenant, "row": row}


@router.delete("/licenses/{license_id}")
def delete_license(request: Request, license_id: str, tenant_id: str | None = None) -> dict[str, Any]:
    tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    deleted = control_plane_store.delete_license(tenant_id=tid, license_id=license_id)
    if not deleted:
        _audit(request, tenant_id=tid, action="license.delete", outcome="not_found", details={"license_id": license_id})
        raise HTTPException(status_code=404, detail="license_not_found")
    _audit(request, tenant_id=tid, action="license.delete", outcome="ok", details={"license_id": license_id})
    return {"ok": True, "tenant_id": tid, "license_id": license_id}

@router.post("/licenses/{license_id}/delete")
def delete_license_post(request: Request, license_id: str, tenant_id: str | None = None) -> dict[str, Any]:
    return delete_license(request=request, license_id=license_id, tenant_id=tenant_id)


def _require_license_tenant_match(request: Request, license_id: str, *, require_admin_write: bool = False) -> str:
    """Bind a license_id to the caller's tenant.

    Resolves the license's owning tenant and forces _scoped_tenant() to use
    it, so a customer admin cannot read or modify licenses that belong to
    another tenant by guessing the license_id. Global admin (tenant=default,
    role=admin) is still allowed cross-tenant via _scoped_tenant() below.
    A missing license is treated as 404 so we don't reveal id existence to
    other tenants via the 403 timing channel.
    """
    license_tenant = control_plane_store.get_license_tenant(license_id=license_id)
    if not license_tenant:
        raise HTTPException(status_code=404, detail="License not found")
    return _scoped_tenant(request, license_tenant, require_admin_write=require_admin_write)


@router.get("/licenses/{license_id}/modules")
def list_license_modules(request: Request, license_id: str) -> dict[str, Any]:
    _require_license_tenant_match(request, license_id)
    return {"ok": True, "license_id": license_id, "rows": control_plane_store.list_license_modules(license_id=license_id)}


@router.put("/licenses/{license_id}/modules")
def set_license_modules(request: Request, license_id: str, payload: LicenseModulesRequest) -> dict[str, Any]:
    tid = _require_license_tenant_match(request, license_id, require_admin_write=True)
    out = {"ok": True, **control_plane_store.set_license_modules(license_id=license_id, modules=payload.modules)}
    _audit(request, tenant_id=tid, action="license.modules.set", outcome="ok", details={"license_id": license_id})
    return out


@router.get("/users")
def list_users(request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    """List users. Two modes:
      - tenant_id="__all__" (or "*"): return EVERY user across every
        tenant. Only the master/global admin (role=admin, tenant=default)
        can call this; everyone else gets 403. Lets the master admin
        manage all tenants/customers from one view.
      - tenant_id=<specific tenant>: existing tenant-scoped behaviour.
        Falls back to the caller's own tenant from the JWT if omitted.
    """
    # Bring /users in line with /customers, /edges, /licenses, /activation-codes:
    # the master admin gets all-tenant rows whenever they ask for `__all__`
    # OR send the legacy `default` (which the portal still sends from cards
    # that pre-date per-customer tenancy). Without this branch, a master
    # opening the workspace right after activating a customer edge sees no
    # admin user for that customer — the customer's admin lives on
    # tenant-cust-..., but the call was scoped to `default`.
    if _master_wants_all_tenants(request, tenant_id):
        rows = control_plane_store.list_users(all_tenants=True)
        return {"ok": True, "tenant_id": "__all__", "rows": rows}
    tid = _scoped_tenant(request, tenant_id)
    return {"ok": True, "tenant_id": tid, "rows": control_plane_store.list_users(tenant_id=tid)}


def _portal_mode() -> bool:
    try:
        from app.services import cloud_services as _cs
        return bool(_cs.portal_mode())
    except Exception:
        return False


def _random_row_password() -> str:
    """A control-plane row on the portal never holds the real password and
    is never blank-hashed (a blank hash authenticates a blank password)."""
    import secrets as _secrets
    return _secrets.token_urlsafe(32)


def _portal_push_password(tid: str, username: str, password: str, row: dict[str, Any], request: Request,
                          action: str) -> None:
    """Portal: the new password goes to Supabase Auth now, or the request fails."""
    from app.services.lite_user_mirror import mirror_user_upsert_sync
    ok, why = mirror_user_upsert_sync(tenant_id=tid, username=username, password=password,
                                      role=str(row.get("role") or "viewer"),
                                      email=str(row.get("recovery_email") or row.get("email") or ""))
    if not ok:
        _audit(request, tenant_id=tid, action=action, outcome="supabase_failed",
               details={"username": username, "reason": why})
        raise HTTPException(status_code=503, detail=f"The password could not be set in Supabase Auth: {why}")


@router.post("/users")
def upsert_user(payload: UserUpsertRequest, request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    # Per-customer tenancy: the user lives on the customer's tenant, not
    # the caller's. master admin creating a Lite user for Customer A
    # writes the user under 'tenant-<A>'. Without a customer_id we fall
    # back to the caller's tenant (master's own staff accounts).
    caller_tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    assigned_tenant = (
        _customer_tenant_id(payload.customer_id) if str(payload.customer_id or "").strip() else caller_tid
    )
    # 2026-08-22 (named seats): validate + apply the seat assignment before the
    # save. Seats travel inside `permissions` so they reach the JWT claim, the
    # users_access doc and both user stores without new plumbing; the legacy
    # access_* flags are derived from them so the static surface guard is
    # untouched. Only runs when the caller actually manages seats.
    if payload.seats is not None:
        _seat_apply(request, payload, assigned_tenant)
    else:
        _seat_preserve(payload)

    # Operator 2026-08-21 (Phase 3): enforce max_studio_admins on user creation.
    try:
        from app.services import license_inspect as _li
        _role_new = str(payload.role or "").strip().lower()
        if _role_new in ("admin", "engineer", "super"):
            _limit = int(_li.get_limit("max_studio_admins") or 0)
            if _limit > 0:
                _existing = control_plane_store.get_user(tenant_id=assigned_tenant, username=payload.username) \
                    if hasattr(control_plane_store, "get_user") else None
                if not _existing and int(_li.count_configured_admin_users() or 0) >= _limit:
                    raise HTTPException(status_code=403, detail=f"License limit reached: {_limit} admin/engineer account(s) allowed")
    except HTTPException:
        raise
    except Exception:
        pass
    # 2026-12-09, owner's design: on the portal Supabase Auth is the only
    # password store. The account is created or updated THERE FIRST, in this
    # request, and a failure fails the request - no row is written that
    # Supabase does not know. The control-plane row then carries role,
    # tenant and e-mail and a RANDOM hash (never blank, never the password).
    _portal = _portal_mode()
    _row_password = payload.password
    if _portal:
        from app.services.lite_user_mirror import mirror_user_upsert_sync
        _ok, _why = mirror_user_upsert_sync(
            tenant_id=assigned_tenant, username=payload.username, password=payload.password,
            role=payload.role, email=(payload.recovery_email or payload.email),
        )
        if not _ok:
            _audit(request, tenant_id=assigned_tenant, action="user.upsert", outcome="supabase_failed",
                   details={"username": payload.username, "reason": _why})
            raise HTTPException(status_code=503, detail=f"The account could not be saved in Supabase Auth: {_why}")
        _row_password = _random_row_password() if payload.password else None
    row = control_plane_store.upsert_user(
        tenant_id=assigned_tenant,
        customer_id=payload.customer_id,
        username=payload.username,
        password=_row_password,
        role=payload.role,
        status=payload.status,
        email=payload.email,
        mfa_enabled=payload.mfa_enabled,
        modules=payload.modules,
        permissions=payload.permissions,
        recovery_email=payload.recovery_email,
    )
    row.pop("password_hash", None)
    _audit(request, tenant_id=assigned_tenant, action="user.upsert", outcome="ok",
           details={"username": payload.username, "assigned_tenant": assigned_tenant})
    # On an edge: mirror the user to Supabase Auth + lite_profiles so the
    # same login works in the cloud Lite app under the same tenant.
    # Best-effort there - the local save above is the edge's source of
    # truth (it must sign people in with no internet), and the mirror only
    # runs once the edge has a cloud database and a licence.
    if not _portal:
        try:
            from app.services.lite_user_mirror import mirror_user_upsert
            mirror_user_upsert(
                tenant_id=assigned_tenant,
                username=payload.username,
                password=payload.password,
                role=payload.role,
                email=(payload.recovery_email or payload.email),
            )
        except Exception:
            pass
    # Cloud cp_users mirror — only when this edge runs in `local`
    # control-plane mode (cloud-mode already writes directly to Supabase
    # via control_plane_store_cloud). Without this hop, edge-created
    # users never propagate to OTHER edges in the same tenant via their
    # cp_users_puller. Best-effort, never blocks the local save.
    try:
        import os as _os, requests as _rq
        backend_mode = str(_os.environ.get("TRUSTNODE_CONTROL_PLANE_BACKEND", "")).strip().lower()
        cloud_url = _resolve_cloud_control_plane_base(request)
        if backend_mode != "cloud" and cloud_url and not _is_same_origin_as_request(cloud_url, request):
            _rq.post(
                f"{cloud_url}/api/control-plane/users",
                params={"tenant_id": assigned_tenant},
                json={
                    "customer_id": payload.customer_id,
                    "username": payload.username,
                    "password": payload.password,
                    "role": payload.role,
                    "status": payload.status,
                    "email": payload.email,
                    "mfa_enabled": payload.mfa_enabled,
                    "modules": payload.modules,
                    "permissions": payload.permissions,
                },
                headers={
                    "Content-Type": "application/json",
                    "Authorization": request.headers.get("Authorization", ""),
                },
                timeout=8,
            )
    except Exception:
        pass
    return {"ok": True, "tenant_id": assigned_tenant, "row": row}


@router.delete("/users/{username}")
def delete_user(request: Request, username: str, tenant_id: str | None = None) -> dict[str, Any]:
    tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    if str(username or "").strip().lower() == "admin":
        raise HTTPException(status_code=400, detail="builtin_admin_cannot_be_deleted")
    # 2026-12-09: on the portal the Supabase Auth account goes FIRST; a
    # failure leaves the row, so the account is never half-deleted into a
    # state where it can still sign in to Lite but not be seen here.
    if _portal_mode():
        from app.services.lite_user_mirror import mirror_user_delete_sync
        _existing = control_plane_store.get_user(tenant_id=tid, username=username) \
            if hasattr(control_plane_store, "get_user") else None
        _ok, _why = mirror_user_delete_sync(tenant_id=tid, username=username,
                                            email=str((_existing or {}).get("recovery_email")
                                                      or (_existing or {}).get("email") or ""))
        if not _ok:
            _audit(request, tenant_id=tid, action="user.delete", outcome="supabase_failed",
                   details={"username": username, "reason": _why})
            raise HTTPException(status_code=503, detail=f"The account could not be removed from Supabase Auth: {_why}")
    deleted = control_plane_store.delete_user(tenant_id=tid, username=username)
    if not deleted:
        _audit(request, tenant_id=tid, action="user.delete", outcome="not_found", details={"username": username})
        raise HTTPException(status_code=404, detail="user_not_found")
    _audit(request, tenant_id=tid, action="user.delete", outcome="ok", details={"username": username})
    # Drop the mirrored Supabase Auth account so the deleted user can't
    # log into Lite anymore. Best-effort (edge only; the portal did it above).
    try:
        from app.services.lite_user_mirror import mirror_user_delete
        if not _portal_mode():
            mirror_user_delete(tenant_id=tid, username=username)
    except Exception:
        pass
    # Cloud cp_users delete in local-mode control plane (same rationale
    # as upsert): keeps other edges' cp_users_puller views consistent.
    try:
        import os as _os, requests as _rq
        backend_mode = str(_os.environ.get("TRUSTNODE_CONTROL_PLANE_BACKEND", "")).strip().lower()
        cloud_url = _resolve_cloud_control_plane_base(request)
        if backend_mode != "cloud" and cloud_url and not _is_same_origin_as_request(cloud_url, request):
            _rq.delete(
                f"{cloud_url}/api/control-plane/users/{username}",
                params={"tenant_id": tid},
                headers={"Authorization": request.headers.get("Authorization", "")},
                timeout=8,
            )
    except Exception:
        pass
    return {"ok": True, "tenant_id": tid, "username": username}

@router.post("/users/{username}/password")
def set_user_password(payload: UserSetPasswordRequest, request: Request, username: str,
                      tenant_id: str | None = None) -> dict[str, Any]:
    """Admin sets a specific password for a user (and optionally flags
    the account so the user must change it on next login)."""
    tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    if not str(payload.password or "").strip():
        raise HTTPException(status_code=400, detail="password_required")
    _portal = _portal_mode()
    if _portal:
        # 2026-12-09: Supabase Auth first, or the request fails; the row
        # keeps a random hash so the host never holds the real password.
        _existing = control_plane_store.get_user(tenant_id=tid, username=username) \
            if hasattr(control_plane_store, "get_user") else None
        if not _existing:
            raise HTTPException(status_code=404, detail="user_not_found")
        _portal_push_password(tid, username, payload.password, _existing, request, "user.password.set")
    row = control_plane_store.set_user_password(
        tenant_id=tid, username=username,
        password=_random_row_password() if _portal else payload.password,
        must_change=bool(payload.must_change),
    )
    if row is None:
        raise HTTPException(status_code=404, detail="user_not_found")
    _audit(request, tenant_id=tid, action="user.password.set", outcome="ok",
           details={"username": username, "must_change": bool(payload.must_change)})
    # Edge: mirror the new password to Supabase Auth so the same credential
    # works in Lite without re-saving the user from the edge UI.
    try:
        from app.services.lite_user_mirror import mirror_user_upsert
        if not _portal:
            mirror_user_upsert(
                tenant_id=tid, username=username,
                password=payload.password,
                role=str(row.get("role") or "viewer"),
                email=str(row.get("recovery_email") or row.get("email") or ""),
            )
    except Exception:
        pass
    return {"ok": True, "tenant_id": tid, "row": row}


@router.post("/users/{username}/password/temp")
def generate_temp_user_password(payload: UserTempPasswordRequest, request: Request,
                                username: str, tenant_id: str | None = None) -> dict[str, Any]:
    """Admin presses the Reset button: backend rolls a strong random
    password, installs it on the user with must_change_password=1, and
    returns the plaintext ONCE so the admin can copy it from the portal
    screen and hand it to the user.
    """
    tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    result = control_plane_store.generate_temp_password(
        tenant_id=tid, username=username, length=int(payload.length or 14),
    )
    if result is None:
        raise HTTPException(status_code=404, detail="user_not_found")
    plaintext, row = result
    _portal = _portal_mode()
    if _portal:
        # 2026-12-09: the temporary password is installed in Supabase Auth
        # now, or the request fails; the row then keeps a random hash so the
        # host never holds the password it just handed out.
        _portal_push_password(tid, username, plaintext, row, request, "user.password.temp")
        control_plane_store.set_user_password(tenant_id=tid, username=username,
                                              password=_random_row_password(), must_change=True)
    _audit(request, tenant_id=tid, action="user.password.temp", outcome="ok",
           details={"username": username})
    # Edge: mirror to Supabase Auth so the user can use the temp password to
    # log into Lite right away (must_change_password is an edge concept
    # — the Lite app shows the change-password modal on first login by
    # reading the flag from /api/auth/login when used through the edge,
    # or operators can simply re-issue from the edge after the user logs
    # in to Lite once. Mirror keeps the credentials in sync regardless).
    try:
        from app.services.lite_user_mirror import mirror_user_upsert
        if not _portal:
            mirror_user_upsert(
                tenant_id=tid, username=username,
                password=plaintext,
                role=str(row.get("role") or "viewer"),
                email=str(row.get("recovery_email") or row.get("email") or ""),
            )
    except Exception:
        pass
    return {"ok": True, "tenant_id": tid, "row": row,
            "temp_password": plaintext, "must_change_password": True}


@router.post("/users/{username}/delete")
def delete_user_post(request: Request, username: str, tenant_id: str | None = None) -> dict[str, Any]:
    return delete_user(request=request, username=username, tenant_id=tenant_id)


@router.post("/activation-code/issue")
def issue_activation_code(payload: ActivationCodeIssueRequest, request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    # The activation code is what the edge reads to know which tenant it
    # belongs to (edge_link/local-finalize uses payload.tenant_id). For
    # per-customer isolation that MUST be the customer's tenant, not the
    # master admin's `default`. Force it here regardless of what the
    # portal sent in the request.
    caller_tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    assigned_tenant = (
        _customer_tenant_id(payload.customer_id) if str(payload.customer_id or "").strip() else caller_tid
    )
    # 2026-07-15: embed the deployment endpoints (resolved: per-tenant over
    # global) INTO the activation code metadata, so the edge learns where the
    # portal / Supabase / AI live the moment it applies the code — no hardcoded
    # URL in the app, no operator URL input. Re-hosting = update the portal's
    # Infrastructure Endpoints, then new codes carry the new host automatically.
    code_metadata = dict(payload.metadata or {})
    try:
        infra = control_plane_store.resolve_infrastructure_endpoints(tenant_id=assigned_tenant)
        if infra:
            # don't clobber an explicit metadata.infrastructure the caller sent
            code_metadata.setdefault("infrastructure", infra)
    except Exception:
        pass
    try:
        row = control_plane_store.issue_activation_code(
            tenant_id=assigned_tenant,
            customer_id=payload.customer_id,
            edge_id=payload.edge_id,
            license_id=payload.license_id,
            edge_name=payload.edge_name,
            ttl_minutes=payload.ttl_minutes,
            metadata=code_metadata,
        )
    except Exception as exc:
        _audit(
            request,
            tenant_id=assigned_tenant,
            action="activation_code.issue",
            outcome="error",
            details={
                "customer_id": payload.customer_id,
                "edge_id": payload.edge_id,
                "license_id": payload.license_id,
                "error": str(exc),
            },
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _audit(
        request,
        tenant_id=assigned_tenant,
        action="activation_code.issue",
        outcome="ok",
        details={
            "customer_id": payload.customer_id,
            "edge_id": payload.edge_id,
            "license_id": payload.license_id,
            "edge_name": payload.edge_name,
            "assigned_tenant": assigned_tenant,
        },
    )
    return {"ok": True, "tenant_id": assigned_tenant, "row": row}


@router.post("/activation-code/apply")
def apply_activation_code(payload: ActivationCodeApplyRequest, request: Request) -> dict[str, Any]:
    auth_payload = getattr(request.state, "user_payload", {}) or {}
    actor_type = "user" if auth_payload else "device"
    actor_id = str(auth_payload.get("sub") or payload.edge_id or "edge")
    try:
        row = control_plane_store.activate_edge_with_code(
            activation_code=payload.activation_code,
            edge_id=payload.edge_id,
            edge_name=payload.edge_name,
            site=payload.site,
            area=payload.area,
            equipment=payload.equipment,
            consume_code=False,
        )
        tid = normalize_tenant_id(str(row.get("tenant_id") or get_current_tenant()))
        control_plane_store.audit(
            actor_type=actor_type,
            actor_id=actor_id,
            tenant_id=tid,
            action="activation_code.apply",
            outcome="ok",
            correlation_id=request.headers.get("X-Correlation-Id", "") or request.headers.get("X-Request-Id", "") or "-",
            details={"edge_id": payload.edge_id},
        )
        # Operator 2026-06-18: mirror the freshly-activated edge into the
        # Windows registry so a future data-folder wipe + reinstall
        # auto-restores the license. Best-effort: failure here doesn't
        # affect the activation itself.
        try:
            control_plane_store.mirror_activation_to_registry()
        except Exception:
            pass
        # 2026-10-22: answer with the LICENCE AND ITS MODULES, not just the
        # activation row.
        #
        # A brand-new machine activates from the login screen, so nobody is
        # signed in and the request carries no Authorization header. The edge
        # then tried to enrich the licence itself with two upstream GETs
        # (/licenses and /licenses/{id}/modules) forwarding that absent
        # header; both were refused, the failure was swallowed by a bare
        # `except Exception: pass`, and `license.modules` arrived empty. The
        # local finalize skips set_license_modules on an empty list, so the
        # edge had NO entitlements - and a licence with no modules gates
        # nothing, which is why every menu showed regardless of what was
        # ticked when the licence was created.
        #
        # The activation code is the authorisation here: it already proved
        # which tenant, customer, edge and licence this machine may have.
        # Returning the entitlements with it means a fresh install needs no
        # second, authenticated call.
        license_payload: dict[str, Any] = {}
        try:
            # The activation ROW is the edge (cp_edges) and carries no
            # license_id; the CODE row does. Resolving it from the code also
            # keeps this honest about which licence the machine was issued.
            lic_id = str(row.get("license_id") or "").strip()
            if not lic_id:
                code_row = control_plane_store.get_activation_code_row(
                    activation_code=payload.activation_code) or {}
                lic_id = str(code_row.get("license_id") or "").strip()
            if lic_id:
                lic_rows = control_plane_store.list_licenses(tenant_id=tid) or []
                lic_row = next(
                    (r for r in lic_rows
                     if str(r.get("license_id") or "").strip() == lic_id),
                    {},
                )
                license_payload = dict(lic_row or {})
                license_payload.setdefault("license_id", lic_id)
                license_payload["modules"] = (
                    control_plane_store.list_license_modules(license_id=lic_id) or []
                )
        except Exception as exc:  # never fail an activation over the extras
            logger.warning("activation apply: could not attach the licence: %s", exc)
        # 2026-10-22: hand the edge a credential it can actually use.
        #
        # cp_users_puller logged into the cloud as TRUSTNODE_CLOUD_BOOTSTRAP_USER
        # / _PASSWORD, which default to "admin"/"admin" - the break-glass master
        # with its default password, which auth.py BLOCKS from the network by
        # design (the release gate asserts that block). So on every customer
        # install the puller got 403 every 30 seconds for ever and portal users
        # never reached the edge, while the activation's own cloud user upsert
        # forwarded an Authorization header that is empty on a machine nobody
        # has signed into yet. User sync was broken in BOTH directions.
        #
        # The activation code is the credential: it already proved which
        # tenant, customer and edge this machine is. Mint a token scoped to
        # that tenant and let the edge use it. It is NOT a global admin - the
        # tenant claim is the customer's own, so it can only ever see and
        # write that customer's users, exactly like their own administrator.
        sync_token = ""
        try:
            from app.auth import create_access_token as _mint
            sync_token = _mint(
                {
                    "username": "edge-sync:%s" % str(row.get("edge_id") or "").strip(),
                    "role": "admin",
                    "tenant_id": tid,
                    "permissions": {},
                    "modules": [],
                },
                expires_seconds=365 * 24 * 3600,
            )
        except Exception as exc:
            logger.warning("activation apply: could not mint the sync token: %s", exc)
        out: dict[str, Any] = {"ok": True, "row": row}
        if license_payload:
            out["license"] = license_payload
        if sync_token:
            out["sync_token"] = sync_token
        return out
    except Exception as exc:
        control_plane_store.audit(
            actor_type=actor_type,
            actor_id=actor_id,
            tenant_id=get_current_tenant(),
            action="activation_code.apply",
            outcome="error",
            correlation_id=request.headers.get("X-Correlation-Id", "") or request.headers.get("X-Request-Id", "") or "-",
            details={"edge_id": payload.edge_id, "error": str(exc)},
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/activation-codes")
def list_activation_codes(request: Request, tenant_id: str | None = None, customer_id: str = "") -> dict[str, Any]:
    if _master_wants_all_tenants(request, tenant_id):
        rows = control_plane_store.list_activation_codes(all_tenants=True, customer_id=customer_id)
        return {"ok": True, "tenant_id": "__all__", "rows": rows}
    tid = _scoped_tenant(request, tenant_id)
    rows = control_plane_store.list_activation_codes(tenant_id=tid, customer_id=customer_id)
    return {"ok": True, "tenant_id": tid, "rows": rows}


@router.put("/activation-codes/{row_id}")
def update_activation_code(row_id: int, payload: ActivationCodeUpdateRequest, request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    try:
        row = control_plane_store.update_activation_code(
            tenant_id=tid,
            row_id=row_id,
            status=payload.status,
            expires_utc=payload.expires_utc,
        )
    except Exception as exc:
        _audit(request, tenant_id=tid, action="activation_code.update", outcome="error", details={"id": row_id, "error": str(exc)})
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _audit(request, tenant_id=tid, action="activation_code.update", outcome="ok", details={"id": row_id, "status": row.get("status")})
    return {"ok": True, "tenant_id": tid, "row": row}


@router.delete("/activation-codes/{row_id}")
def delete_activation_code(row_id: int, request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    deleted = control_plane_store.delete_activation_code(tenant_id=tid, row_id=row_id)
    if not deleted:
        _audit(request, tenant_id=tid, action="activation_code.delete", outcome="not_found", details={"id": row_id})
        raise HTTPException(status_code=404, detail="activation_code_not_found")
    _audit(request, tenant_id=tid, action="activation_code.delete", outcome="ok", details={"id": row_id})
    return {"ok": True, "tenant_id": tid, "id": row_id}


@router.post("/activation-codes/{row_id}/delete")
def delete_activation_code_post(row_id: int, request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    return delete_activation_code(row_id=row_id, request=request, tenant_id=tenant_id)


@router.post("/password-reset/issue")
def issue_password_reset(payload: PasswordResetIssueRequest, request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    row = control_plane_store.issue_password_reset(
        tenant_id=tid,
        username=payload.username,
        ttl_minutes=payload.ttl_minutes,
    )
    _audit(request, tenant_id=tid, action="password_reset.issue", outcome="ok", details={"username": payload.username})
    return {"ok": True, "tenant_id": tid, "row": row}


@router.post("/password-reset/apply")
def apply_password_reset(payload: PasswordResetApplyRequest, request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    tid = _scoped_tenant(request, tenant_id, require_admin_write=True)
    try:
        row = control_plane_store.reset_password_with_token(
            tenant_id=tid,
            username=payload.username,
            reset_token=payload.reset_token,
            new_password=payload.new_password,
        )
        row.pop("password_hash", None)
        _audit(request, tenant_id=tid, action="password_reset.apply", outcome="ok", details={"username": payload.username})
        return {"ok": True, "tenant_id": tid, "row": row}
    except Exception as exc:
        _audit(
            request,
            tenant_id=tid,
            action="password_reset.apply",
            outcome="error",
            details={"username": payload.username, "error": str(exc)},
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/password-reset/public/issue")
def issue_password_reset_public(payload: PasswordResetPublicIssueRequest, request: Request) -> dict[str, Any]:
    _check_public_reset_rate(request)
    username = str(payload.username or "").strip()
    if not username:
        raise HTTPException(status_code=400, detail="username_required")
    tid = normalize_tenant_id(str(payload.tenant_id or get_current_tenant()))
    row = control_plane_store.issue_password_reset(
        tenant_id=tid,
        username=username,
        ttl_minutes=max(1, int(payload.ttl_minutes or 15)),
    )
    control_plane_store.audit(
        actor_type="system",
        actor_id="public",
        tenant_id=tid,
        action="password_reset.public_issue",
        outcome="ok",
        correlation_id=request.headers.get("X-Correlation-Id", "") or request.headers.get("X-Request-Id", "") or "-",
        details={"username": username},
    )
    # 2026-10-20 (SECURITY): this used to `return {"row": row}`, and row
    # carries "reset_token". The endpoint takes NO credentials, so anyone who
    # could reach the portal could ask for any username's token and hand it
    # straight to /password-reset/public/apply - account takeover in two
    # requests, `master` included. Confirmed reachable on the public
    # internet.
    #
    # A reset code is only a secret while it travels to the ACCOUNT OWNER.
    # It now goes out by email and never back to the caller, and the reply is
    # identical whether or not the user exists so this cannot be used to
    # discover usernames either.
    email = ""
    try:
        email = _registered_email(tid, username)
    except Exception:
        email = ""
    sent, reason = recovery_codes.send_code(email, otp_type=recovery_codes.OTP_RECOVERY)
    control_plane_store.audit(
        actor_type="system",
        actor_id="public",
        tenant_id=tid,
        action="password_reset.public_issue.delivery",
        outcome="ok" if sent else "error",
        correlation_id=request.headers.get("X-Correlation-Id", "") or "-",
        details={"username": username, "delivered": bool(sent), "reason": reason},
    )
    return {"ok": True, "message": _GENERIC_RESET_REPLY}


@router.post("/password-reset/public/apply")
def apply_password_reset_public(payload: PasswordResetPublicApplyRequest, request: Request) -> dict[str, Any]:
    username = str(payload.username or "").strip()
    reset_token = str(payload.reset_token or "").strip()
    new_password = str(payload.new_password or "")
    if not username or not reset_token or not new_password:
        raise HTTPException(status_code=400, detail="username_reset_token_new_password_required")
    if len(new_password) < 8:
        raise HTTPException(status_code=400, detail="password_too_short")
    tid = normalize_tenant_id(str(payload.tenant_id or get_current_tenant()))
    _check_public_reset_rate(request)

    # 2026-10-20: the code the operator received came from Supabase, so
    # Supabase is what verifies it. Succeeding returns an access token for
    # that user, which is what authorises the new password - the change is
    # authorised by the code itself, not by anything this process holds.
    try:
        email = _registered_email(tid, username)
    except Exception:
        email = ""
    if recovery_codes.is_deliverable(email):
        ok, access_token, reason = recovery_codes.verify_code(
            email, reset_token, otp_type=recovery_codes.OTP_RECOVERY)
        if ok and access_token:
            set_ok, set_reason = recovery_codes.set_password_with_token(
                access_token, new_password)
            control_plane_store.audit(
                actor_type="system", actor_id="public", tenant_id=tid,
                action="password_reset.public_apply",
                outcome="ok" if set_ok else "error",
                correlation_id=request.headers.get("X-Correlation-Id", "") or "-",
                details={"username": username, "via": "supabase_otp",
                         "reason": set_reason},
            )
            if set_ok:
                return {"ok": True, "tenant_id": tid}
            raise HTTPException(status_code=400, detail="password_not_set")
        # Fall through: an edge-issued token still verifies locally below.

    try:
        row = control_plane_store.reset_password_with_token(
            tenant_id=tid,
            username=username,
            reset_token=reset_token,
            new_password=new_password,
        )
        row.pop("password_hash", None)
        row.pop("reset_token", None)
        control_plane_store.audit(
            actor_type="system",
            actor_id="public",
            tenant_id=tid,
            action="password_reset.public_apply",
            outcome="ok",
            correlation_id=request.headers.get("X-Correlation-Id", "") or request.headers.get("X-Request-Id", "") or "-",
            details={"username": username},
        )
        return {"ok": True, "tenant_id": tid}
    except Exception as exc:
        control_plane_store.audit(
            actor_type="system",
            actor_id="public",
            tenant_id=tid,
            action="password_reset.public_apply",
            outcome="error",
            correlation_id=request.headers.get("X-Correlation-Id", "") or request.headers.get("X-Request-Id", "") or "-",
            details={"username": username, "error": str(exc)},
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/summary")
def tenant_summary(request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    tid = _scoped_tenant(request, tenant_id)
    return {"ok": True, "tenant_id": tid, **control_plane_store.tenant_summary(tenant_id=tid)}


@router.get("/runtime-context")
def runtime_context(request: Request) -> dict[str, Any]:
    payload = _require_auth_payload(request)
    tenant_id = normalize_tenant_id(str(payload.get("tenant_id") or get_current_tenant()))
    return {
        "ok": True,
        "tenant_id": tenant_id,
        "username": str(payload.get("sub") or ""),
        "role": str(payload.get("role") or "viewer"),
        "modules": payload.get("modules") or [],
        "permissions": payload.get("permissions") or {},
        "edges": control_plane_store.list_edges(tenant_id=tenant_id),
        "customers": control_plane_store.list_customers(tenant_id=tenant_id),
    }


@router.get("/edge-bootstrap-status")
def edge_bootstrap_status(request: Request) -> dict[str, Any]:
    tid = _scoped_tenant(request, None)
    diag = telemetry_service.diagnostics()
    ingest_url = str(diag.get("vps_ingest_url") or "").strip()
    device_token_mode = str(diag.get("device_token_mode") or "gateway_auto_issue")
    outbox_depth = int(diag.get("outbox_depth") or 0)
    return {
        "ok": True,
        "tenant_id": tid,
        "ingest_ready": bool(ingest_url),
        "ingest_url": ingest_url,
        "device_token_mode": device_token_mode,
        "outbox_depth": outbox_depth,
        "oldest_unsynced_sample_ts_utc": diag.get("oldest_unsynced_sample_ts_utc"),
        "last_outbox_error": diag.get("last_outbox_error"),
        "by_gateway": diag.get("outbox_by_gateway") or [],
    }


@router.post("/provision/customer-bundle")
def provision_customer_bundle(payload: CustomerBundleProvisionRequest, request: Request) -> dict[str, Any]:
    user_payload = _require_auth_payload(request)
    if not _is_global_admin(user_payload):
        raise HTTPException(status_code=403, detail="Global admin required")
    license_id = str(payload.license_id or "").strip() or f"lic-{normalize_tenant_id(payload.tenant_id)}"
    row = control_plane_store.provision_customer_bundle(
        tenant_id=payload.tenant_id,
        tenant_name=payload.tenant_name,
        primary_domain=payload.primary_domain,
        timezone_name=payload.timezone,
        customer_id=payload.customer_id,
        company_name=payload.company_name,
        contact_email=payload.contact_email,
        admin_username=payload.admin_username,
        admin_password=payload.admin_password,
        license_id=license_id,
        plan_code=payload.plan_code,
        max_edges=payload.max_edges,
        max_users=payload.max_users,
        modules=payload.modules,
    )
    _audit(
        request,
        tenant_id=normalize_tenant_id(payload.tenant_id),
        action="customer_bundle.provision",
        outcome="ok",
        details={
            "tenant_id": payload.tenant_id,
            "customer_id": payload.customer_id,
            "primary_domain": payload.primary_domain,
            "license_id": license_id,
        },
    )
    return {"ok": True, "row": row}


@router.get("/portal-context")
def portal_context(request: Request) -> dict[str, Any]:
    host = str(request.headers.get("host") or "").strip().lower().split(":")[0]
    tenant = control_plane_store.get_tenant_by_domain(host=host) if host else None
    if not tenant:
        return {"ok": True, "host": host, "resolved": False}
    tid = normalize_tenant_id(str(tenant.get("tenant_id") or "default"))
    return {
        "ok": True,
        "resolved": True,
        "host": host,
        "tenant_id": tid,
        "tenant_name": str(tenant.get("name") or tid),
        "primary_domain": str(tenant.get("primary_domain") or ""),
        "timezone": str(tenant.get("timezone") or "UTC"),
        "summary": control_plane_store.tenant_summary(tenant_id=tid).get("counts") or {},
    }


@router.post("/edge-link/bootstrap")
def edge_link_bootstrap(payload: ActivationCodeApplyRequest, request: Request) -> dict[str, Any]:
    cloud_url = _resolve_cloud_control_plane_base(request)
    try:
        row = control_plane_store.build_edge_bootstrap_payload(
            activation_code=payload.activation_code,
            edge_id=payload.edge_id,
            edge_name=payload.edge_name,
            site=payload.site,
            area=payload.area,
            equipment=payload.equipment,
            cloud_url=cloud_url,
        )
        control_plane_store.audit(
            actor_type="device",
            actor_id=str(payload.edge_id or "edge"),
            tenant_id=normalize_tenant_id(str(row.get("tenant_id") or "default")),
            action="edge_link.bootstrap",
            outcome="ok",
            correlation_id=request.headers.get("X-Correlation-Id", "") or request.headers.get("X-Request-Id", "") or "-",
            details={"edge_id": payload.edge_id},
        )
        return {"ok": True, "row": row}
    except Exception as exc:
        if "activation_code_not_found" in str(exc or "") and cloud_url and (not _is_same_origin_as_request(cloud_url, request)):
            try:
                safe_admin_username = str(getattr(payload, "admin_username", "admin") or "admin").strip() or "admin"
                safe_admin_password = str(getattr(payload, "admin_password", "") or "")
                upstream = requests.post(
                    f"{cloud_url}/api/control-plane/edge-link/bootstrap",
                    json={
                        "activation_code": payload.activation_code,
                        "edge_id": payload.edge_id,
                        "edge_name": payload.edge_name,
                        "site": payload.site,
                        "area": payload.area,
                        "equipment": payload.equipment,
                        "admin_username": safe_admin_username,
                        "admin_password": safe_admin_password,
                    },
                    headers={"Content-Type": "application/json"},
                    timeout=20,
                )
                if 200 <= upstream.status_code < 300:
                    data = upstream.json()
                    row = data.get("row") if isinstance(data, dict) and isinstance(data.get("row"), dict) else (data if isinstance(data, dict) else {})
                    if isinstance(row, dict):
                        tid = normalize_tenant_id(str(row.get("tenant_id") or "default"))
                        eid = str(row.get("edge_id") or payload.edge_id or "").strip()
                        if eid:
                            control_plane_store.upsert_edge(
                                tenant_id=tid,
                                edge_id=eid,
                                edge_name=str(row.get("edge_name") or payload.edge_name or eid),
                                customer_id=str(row.get("customer_id") or "").strip(),
                                site=str(row.get("site") or payload.site or ""),
                                area=str(row.get("area") or payload.area or ""),
                                equipment=str(row.get("equipment") or payload.equipment or ""),
                                status="active",
                                metadata={"activated_via": "code", "source": "cloud_bootstrap_proxy"},
                            )
                    if isinstance(data, dict) and data.get("ok"):
                        return {"ok": True, "row": row}
                    return {"ok": True, "row": row}
                try:
                    detail = (upstream.json() or {}).get("detail")
                except Exception:
                    detail = upstream.text
                raise ValueError(str(detail or f"upstream_error_{upstream.status_code}"))
            except Exception as up_exc:
                exc = up_exc
        control_plane_store.audit(
            actor_type="device",
            actor_id=str(payload.edge_id or "edge"),
            tenant_id=get_current_tenant(),
            action="edge_link.bootstrap",
            outcome="error",
            correlation_id=request.headers.get("X-Correlation-Id", "") or request.headers.get("X-Request-Id", "") or "-",
            details={"edge_id": payload.edge_id, "error": str(exc)},
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/edge-link/register")
def edge_link_register(payload: EdgeRegisterRequest, request: Request) -> dict[str, Any]:
    cloud_url = _resolve_cloud_control_plane_base(request)
    admin_username = str(payload.admin_username or "").strip() or "admin"
    admin_password = str(payload.admin_password or "").strip() or "admin"
    try:
        proxied_row: dict[str, Any] | None = None
        def _extract_scope_from_upstream(data: dict[str, Any] | None) -> tuple[str, str, str]:
            d = data or {}
            nested = d.get("row") if isinstance(d.get("row"), dict) else {}
            tenant_val = str(d.get("tenant_id") or nested.get("tenant_id") or "").strip()
            customer_val = str(d.get("customer_id") or nested.get("customer_id") or "").strip()
            license_val = str(d.get("license_id") or nested.get("license_id") or "").strip()
            if not license_val:
                lic_obj = nested.get("license") if isinstance(nested.get("license"), dict) else {}
                license_val = str(lic_obj.get("license_id") or "").strip()
            return tenant_val, customer_val, license_val
        try:
            row = control_plane_store.build_edge_bootstrap_payload(
                activation_code=payload.activation_code,
                edge_id=payload.edge_id,
                edge_name=payload.edge_name,
                site=payload.site,
                area=payload.area,
                equipment=payload.equipment,
                cloud_url=cloud_url,
            )
        except Exception as bootstrap_exc:
            # Desktop/local edge can run against a local app-store where control-plane
            # rows are absent or stale. Resolve activation against cloud control-plane
            # for any activation-related local resolution error.
            bootstrap_err = str(bootstrap_exc or "")
            should_try_cloud = cloud_url and (not _is_same_origin_as_request(cloud_url, request)) and (
                "activation_code_" in bootstrap_err
                or "activation_" in bootstrap_err
            )
            if should_try_cloud:
                upstream = requests.post(
                    f"{cloud_url}/api/control-plane/edge-link/register",
                    json={
                        "activation_code": payload.activation_code,
                        "edge_id": payload.edge_id,
                        "edge_name": payload.edge_name,
                        "site": payload.site,
                        "area": payload.area,
                        "equipment": payload.equipment,
                        "admin_username": payload.admin_username,
                        "admin_password": admin_password,
                    },
                    headers={"Content-Type": "application/json"},
                    timeout=20,
                )
                if 200 <= upstream.status_code < 300:
                    data = upstream.json() if upstream.text else {}
                    if isinstance(data, dict) and data.get("ok"):
                        proxied_row = dict(data)
                        upstream_tenant_id, upstream_customer_id, upstream_license_id = _extract_scope_from_upstream(proxied_row)
                        upstream_license_obj: dict[str, Any] = {"license_id": str(upstream_license_id or data.get("license_id") or "")}
                        # 2026-10-22: prefer the licence the cloud returned WITH the
                        # activation. The enrichment below forwards this request's
                        # Authorization header, and on a brand-new machine there is
                        # none - the operator activates from the login screen - so
                        # both GETs were refused, the failure was swallowed, and the
                        # module entitlements arrived empty. An edge with no modules
                        # gates nothing, so every menu showed regardless of what was
                        # ticked on the licence. /activation-code/apply now answers
                        # with the licence and its modules, authorised by the code
                        # itself; the enrichment stays as a fallback for callers that
                        # ARE signed in.
                        _upstream_lic = data.get("license")
                        if isinstance(_upstream_lic, dict) and _upstream_lic:
                            upstream_license_obj.update(_upstream_lic)
                            if not str(upstream_license_obj.get("license_id") or "").strip():
                                upstream_license_obj["license_id"] = str(
                                    upstream_license_id or data.get("license_id") or "")
                        # Enrich proxied license payload with full cloud license details/modules so local finalize
                        # can persist start/end and module entitlements immediately.
                        try:
                            if cloud_url and upstream_license_obj.get("license_id") and not (
                                    isinstance(upstream_license_obj.get("modules"), list)
                                    and upstream_license_obj.get("modules")):
                                tenant_q = str(upstream_tenant_id or "default")
                                auth = str(request.headers.get("Authorization") or "").strip()
                                fwd_headers = {"Content-Type": "application/json"}
                                if auth:
                                    fwd_headers["Authorization"] = auth
                                lic_res = requests.get(
                                    f"{cloud_url}/api/control-plane/licenses?tenant_id={requests.utils.quote(tenant_q, safe='')}",
                                    headers=fwd_headers,
                                    timeout=15,
                                )
                                if 200 <= lic_res.status_code < 300:
                                    rows = (lic_res.json() or {}).get("rows") if lic_res.text else []
                                    if isinstance(rows, list):
                                        hit = next(
                                            (
                                                r
                                                for r in rows
                                                if str((r or {}).get("license_id") or "").strip()
                                                == str(upstream_license_obj.get("license_id") or "").strip()
                                            ),
                                            None,
                                        )
                                        if isinstance(hit, dict):
                                            upstream_license_obj.update(hit)
                                mod_res = requests.get(
                                    f"{cloud_url}/api/control-plane/licenses/{requests.utils.quote(str(upstream_license_obj.get('license_id') or ''), safe='')}/modules",
                                    headers=fwd_headers,
                                    timeout=15,
                                )
                                if 200 <= mod_res.status_code < 300:
                                    mod_rows = (mod_res.json() or {}).get("rows") if mod_res.text else []
                                    if isinstance(mod_rows, list):
                                        upstream_license_obj["modules"] = mod_rows
                        except Exception:
                            pass
                        row = {
                            "tenant_id": str(upstream_tenant_id or "default"),
                            "customer_id": str(upstream_customer_id or ""),
                            "edge_id": str(data.get("edge_id") or payload.edge_id),
                            "edge_name": str(data.get("edge_name") or payload.edge_name or payload.edge_id),
                            "site": str(data.get("site") or payload.site or ""),
                            "area": str(data.get("area") or payload.area or ""),
                            "equipment": str(data.get("equipment") or payload.equipment or ""),
                            "primary_domain": str(data.get("primary_domain") or ""),
                            "cloud_api_url": str(data.get("cloud_api_url") or cloud_url or ""),
                            "license": upstream_license_obj,
                            # 2026-10-22: carry the cloud's tenant-scoped sync
                            # credential through to the client, which hands it
                            # to local-finalize. Dropping it here would leave
                            # cp_users_puller with no usable credential and
                            # portal users would never reach this edge.
                            "sync_token": str(data.get("sync_token") or ""),
                            "app_settings_patch": {},
                        }
                    else:
                        return {"ok": True, "row": data}
                else:
                    try:
                        detail = (upstream.json() or {}).get("detail")
                    except Exception:
                        detail = upstream.text
                    raise ValueError(str(detail or f"upstream_error_{upstream.status_code}")) from bootstrap_exc
            else:
                raise
        # Finalize one-time activation only at registration commit (local store path).
        if proxied_row is None:
            control_plane_store.activate_edge_with_code(
                activation_code=payload.activation_code,
                edge_id=payload.edge_id,
                edge_name=payload.edge_name,
                site=payload.site,
                area=payload.area,
                equipment=payload.equipment,
                consume_code=True,
            )
        # Safety fallback: always resolve customer/license scope from activation record.
        # Some legacy bootstrap paths can return incomplete customer linkage.
        resolved_customer_id = str(row.get("customer_id") or "").strip()
        resolved_license_id = str((row.get("license") or {}).get("license_id") or "").strip()
        activation_row = control_plane_store.get_activation_code_row(activation_code=payload.activation_code) or {}
        if not resolved_customer_id or not resolved_license_id:
            try:
                probe = control_plane_store.activate_edge_with_code(
                    activation_code=payload.activation_code,
                    edge_id=str(row.get("edge_id") or payload.edge_id or ""),
                    edge_name=str(row.get("edge_name") or payload.edge_name or ""),
                    site=str(row.get("site") or payload.site or ""),
                    area=str(row.get("area") or payload.area or ""),
                    equipment=str(row.get("equipment") or payload.equipment or ""),
                    consume_code=False,
                )
                resolved_customer_id = resolved_customer_id or str(probe.get("customer_id") or "").strip()
                resolved_license_id = resolved_license_id or str((probe.get("license") or {}).get("license_id") or "").strip()
            except Exception:
                pass
        if proxied_row is not None and cloud_url and (not resolved_customer_id or not resolved_license_id):
            try:
                upstream_bootstrap = requests.post(
                    f"{cloud_url}/api/control-plane/edge-link/bootstrap",
                    json={
                        "activation_code": payload.activation_code,
                        "edge_id": str(row.get("edge_id") or payload.edge_id or ""),
                        "edge_name": str(row.get("edge_name") or payload.edge_name or ""),
                        "site": str(row.get("site") or payload.site or ""),
                        "area": str(row.get("area") or payload.area or ""),
                        "equipment": str(row.get("equipment") or payload.equipment or ""),
                    },
                    headers={"Content-Type": "application/json"},
                    timeout=20,
                )
                if 200 <= upstream_bootstrap.status_code < 300:
                    b = upstream_bootstrap.json() if upstream_bootstrap.text else {}
                    if isinstance(b, dict):
                        b_row = b.get("row") if isinstance(b.get("row"), dict) else b
                        resolved_customer_id = resolved_customer_id or str(b_row.get("customer_id") or "").strip()
                        if not resolved_license_id:
                            lic_obj = b_row.get("license") if isinstance(b_row.get("license"), dict) else {}
                            resolved_license_id = str(
                                b_row.get("license_id") or lic_obj.get("license_id") or ""
                            ).strip()
            except Exception:
                pass
        resolved_customer_id = resolved_customer_id or str(activation_row.get("customer_id") or "").strip()
        resolved_license_id = resolved_license_id or str(activation_row.get("license_id") or "").strip()
        tenant_id = normalize_tenant_id(str(row.get("tenant_id") or activation_row.get("tenant_id") or "default"))
        # Last-mile scope recovery for legacy/incomplete activation records:
        # derive customer from license mapping, or derive license from customer mapping.
        if not resolved_customer_id and resolved_license_id:
            try:
                lic_rows = control_plane_store.list_licenses(tenant_id=tenant_id) or []
                lic_match = next(
                    (r for r in lic_rows if str(r.get("license_id") or "").strip() == resolved_license_id),
                    None,
                )
                resolved_customer_id = str((lic_match or {}).get("customer_id") or "").strip()
            except Exception:
                pass
        if resolved_customer_id and not resolved_license_id:
            try:
                lic = control_plane_store.get_license_for_customer(
                    tenant_id=tenant_id,
                    customer_id=resolved_customer_id,
                ) or {}
                resolved_license_id = str(lic.get("license_id") or "").strip()
            except Exception:
                pass
        scope_incomplete = False
        scope_warnings: list[str] = []
        if not resolved_customer_id:
            scope_incomplete = True
            scope_warnings.append("customer_id_missing")
        if not resolved_license_id:
            scope_incomplete = True
            scope_warnings.append("license_id_missing")
        if scope_incomplete:
            raise ValueError(
                "activation_scope_resolution_failed:" + ",".join(scope_warnings)
            )
        # Create/refresh tenant admin in control-plane auth store.
        # This is mandatory for first login after activation.
        local_user_row = control_plane_store.upsert_user(
            tenant_id=tenant_id,
            customer_id=resolved_customer_id,
            username=admin_username,
            password=admin_password,
            role="admin",
            status="active",
            email="",
            mfa_enabled=False,
            modules=[],
            permissions={},
        )
        if not local_user_row:
            raise ValueError("activation_admin_user_create_failed_local")
        if str(local_user_row.get("customer_id") or "").strip() != resolved_customer_id:
            raise ValueError("activation_admin_user_scope_mismatch")

        # When activation was proxied to cloud control-plane, force cloud-side user upsert too.
        # This guarantees portal users list + hosted login can immediately authenticate.
        cloud_user_sync_ok = True
        cloud_user_sync_error = ""
        if proxied_row is not None and cloud_url:
            try:
                upstream_user = requests.post(
                    f"{cloud_url}/api/control-plane/users?tenant_id={tenant_id}",
                    json={
                        "customer_id": resolved_customer_id,
                        "username": admin_username,
                        "password": admin_password,
                        "role": "admin",
                        "status": "active",
                        "email": "",
                        "mfa_enabled": False,
                        "modules": [],
                        "permissions": {},
                    },
                    headers={
                        "Content-Type": "application/json",
                        # Reuse caller auth if available so cloud endpoint can authorize admin write.
                        "Authorization": request.headers.get("Authorization", ""),
                    },
                    timeout=20,
                )
                if not (200 <= upstream_user.status_code < 300):
                    try:
                        detail = (upstream_user.json() or {}).get("detail")
                    except Exception:
                        detail = upstream_user.text
                    cloud_user_sync_ok = False
                    cloud_user_sync_error = str(detail or f"cloud_user_upsert_failed_{upstream_user.status_code}")
            except Exception as exc:
                cloud_user_sync_ok = False
                cloud_user_sync_error = str(exc)

        # Materialize local bootstrap so first login works immediately.
        try:
            existing = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
            users_access = existing.get("users_access") if isinstance(existing.get("users_access"), dict) else {}
            users = users_access.get("users") if isinstance(users_access.get("users"), list) else []
            next_users = []
            replaced = False
            for u in users:
                if not isinstance(u, dict):
                    continue
                if str(u.get("username") or "").strip() == admin_username:
                    next_users.append(
                        {
                            "username": admin_username,
                            "password": admin_password,
                            "role": "admin",
                            "permissions": u.get("permissions") or {},
                            "modules": u.get("modules") or [],
                            "tenant_id": tenant_id,
                        }
                    )
                    replaced = True
                else:
                    next_users.append(dict(u))
            if not replaced:
                next_users.append(
                    {
                        "username": admin_username,
                        "password": admin_password,
                        "role": "admin",
                        "permissions": {},
                        "modules": [],
                        "tenant_id": tenant_id,
                    }
                )
            app_settings_patch = dict(row.get("app_settings_patch") or {})
            app_settings_patch["edge_id"] = str(row.get("edge_id") or payload.edge_id)
            app_settings_patch["edge_name"] = str(row.get("edge_name") or payload.edge_name or payload.edge_id)
            app_settings_patch["customer_id"] = resolved_customer_id
            app_settings_patch["edge_linked"] = True
            app_settings_patch["license_id"] = resolved_license_id
            app_settings_patch["edge_profile"] = {
                "edge_id": str(row.get("edge_id") or payload.edge_id or ""),
                "edge_name": str(row.get("edge_name") or payload.edge_name or payload.edge_id or ""),
                # See edge-link/local-finalize: linked_customer_id /
                # linked_license_id are what _build_scope_key reads to
                # route scoped writes (dashboards, alarms, etc.) to a row
                # Lite can filter by customer.
                "linked_customer_id": resolved_customer_id,
                "linked_license_id": resolved_license_id,
                "description": "",
                "location": " / ".join(
                    [p for p in [str(payload.site or "").strip(), str(payload.area or "").strip()] if p]
                ),
                "machine_group": str(payload.equipment or "").strip(),
            }
            app_store.save_bootstrap(
                {
                    "app_settings": app_settings_patch,
                    "users_access": {
                        "users": next_users,
                        "current_user": admin_username,
                    },
                },
                actor=f"edge_register:{admin_username}",
            )
            telemetry_service.configure_from_bootstrap({"data": app_store.get_bootstrap(prefer_cloud_reads=False)})
            # Operator 2026-06-29 (Bug C): when an edge re-activates with
            # a new edge_id under the SAME (tenant, customer), copy any
            # per-domain scoped configs (database_configurations,
            # gateway_configurations, dashboard_configurations, alarms_setup,
            # triggers_limits, ...) from the previous edge_id forward so
            # the operator doesn't have to re-enter them. Strict guard:
            # only copy across scopes where tenant AND customer match
            # exactly — never cross customer/tenant boundaries.
            try:
                _carry = app_store.carry_forward_scope_configs(
                    tenant_id=tenant_id,
                    customer_id=resolved_customer_id,
                    new_edge_id=str(row.get("edge_id") or payload.edge_id),
                )
                if _carry.get("copied"):
                    logger.info(
                        "edge_reactivation_carry_forward: tenant=%s customer=%s edge=%s copied=%s skipped=%s",
                        tenant_id, resolved_customer_id,
                        str(row.get("edge_id") or payload.edge_id),
                        _carry.get("copied"), _carry.get("skipped"),
                    )
            except Exception as _carry_exc:
                logger.warning("carry_forward_scope_configs failed: %s", _carry_exc)
        except Exception:
            # Cloud-side registration should not fail due to optional local bootstrap materialization.
            pass
        control_plane_store.audit(
            actor_type="device",
            actor_id=str(payload.edge_id or "edge"),
            tenant_id=tenant_id,
            action="edge_link.register",
            outcome="ok",
            correlation_id=request.headers.get("X-Correlation-Id", "") or request.headers.get("X-Request-Id", "") or "-",
            details={"edge_id": payload.edge_id, "admin_username": admin_username},
        )
        response_license = dict(row.get("license") or {})
        response_license_id = str(response_license.get("license_id") or resolved_license_id or "").strip()
        local_modules = (
            control_plane_store.list_license_modules(license_id=response_license_id)
            if response_license_id
            else []
        )
        existing_modules = response_license.get("modules") if isinstance(response_license.get("modules"), list) else []
        response_license["modules"] = local_modules or existing_modules or []
        return {
            "ok": True,
            "tenant_id": tenant_id,
            "edge_id": str(row.get("edge_id") or payload.edge_id),
            "edge_name": str(row.get("edge_name") or payload.edge_name or payload.edge_id),
            "customer_id": resolved_customer_id,
            "license_id": resolved_license_id,
            "license": response_license,
            "cloud_api_url": str(row.get("cloud_api_url") or ""),
            "primary_domain": str(row.get("primary_domain") or ""),
            "site": str(row.get("site") or payload.site or ""),
            "area": str(row.get("area") or payload.area or ""),
            "equipment": str(row.get("equipment") or payload.equipment or ""),
            "scope_incomplete": scope_incomplete,
            "scope_warnings": scope_warnings,
            "cloud_user_sync_ok": cloud_user_sync_ok,
            "cloud_user_sync_error": cloud_user_sync_error,
        }
    except Exception as exc:
        # Idempotent recovery: allow re-link using an already consumed activation code.
        if "activation_code_used" in str(exc or ""):
            try:
                activation_row = control_plane_store.get_activation_code_row(activation_code=payload.activation_code) or {}
                tenant_id = normalize_tenant_id(str(activation_row.get("tenant_id") or get_current_tenant()))
                resolved_edge_id = str(activation_row.get("edge_id") or payload.edge_id or "").strip()
                resolved_customer_id = str(activation_row.get("customer_id") or "").strip()
                resolved_license_id = str(activation_row.get("license_id") or "").strip()
                if not resolved_edge_id:
                    raise ValueError("edge_id_missing_for_used_activation_code")

                control_plane_store.upsert_edge(
                    tenant_id=tenant_id,
                    edge_id=resolved_edge_id,
                    edge_name=str(activation_row.get("edge_name") or payload.edge_name or resolved_edge_id),
                    customer_id=resolved_customer_id,
                    site=str(payload.site or ""),
                    area=str(payload.area or ""),
                    equipment=str(payload.equipment or ""),
                    status="active",
                    metadata={"source": "activation_code_used_relink", "license_id": resolved_license_id},
                )

                # Cloud bootstrap is public (activation-code based) and can return authoritative
                # license start/end/modules even when activation code has already been consumed.
                try:
                    cloud_url = _resolve_cloud_control_plane_base(request)
                    if cloud_url and (not _is_same_origin_as_request(cloud_url, request)):
                        b = requests.post(
                            f"{cloud_url}/api/control-plane/edge-link/bootstrap",
                            json={
                                "activation_code": payload.activation_code,
                                "edge_id": resolved_edge_id,
                                "edge_name": str(activation_row.get("edge_name") or payload.edge_name or resolved_edge_id),
                                "site": str(payload.site or ""),
                                "area": str(payload.area or ""),
                                "equipment": str(payload.equipment or ""),
                            },
                            headers={"Content-Type": "application/json"},
                            timeout=20,
                        )
                        if 200 <= b.status_code < 300:
                            data = b.json() if b.text else {}
                            brow = data.get("row") if isinstance(data, dict) and isinstance(data.get("row"), dict) else (data if isinstance(data, dict) else {})
                            lic_obj = brow.get("license") if isinstance(brow.get("license"), dict) else {}
                            lic_id = str(lic_obj.get("license_id") or resolved_license_id or "").strip()
                            if lic_id:
                                control_plane_store.upsert_license(
                                    tenant_id=tenant_id,
                                    license_id=lic_id,
                                    customer_id=resolved_customer_id,
                                    plan_code=str(lic_obj.get("plan_code") or "standard"),
                                    status=str(lic_obj.get("status") or "active"),
                                    start_utc=str(lic_obj.get("start_utc") or ""),
                                    end_utc=str(lic_obj.get("end_utc") or ""),
                                    max_edges=max(0, int(lic_obj.get("max_edges") or 0)),
                                    max_users=max(0, int(lic_obj.get("max_users") or 0)),
                                    metadata={"source": "activation_code_used_relink_bootstrap"},
                                )
                                if isinstance(lic_obj.get("modules"), list):
                                    control_plane_store.set_license_modules(
                                        license_id=lic_id,
                                        modules=list(lic_obj.get("modules") or []),
                                    )
                                resolved_license_id = lic_id
                except Exception:
                    pass

                control_plane_store.upsert_user(
                    tenant_id=tenant_id,
                    customer_id=resolved_customer_id,
                    username=admin_username,
                    password=admin_password,
                    role="admin",
                    status="active",
                    email="",
                    mfa_enabled=False,
                    modules=[],
                    permissions={},
                )

                app_store.save_bootstrap(
                    {
                        "app_settings": {
                            "tenant_login_realm": tenant_id,
                            "tenant_id": tenant_id,
                            "edge_id": resolved_edge_id,
                            "edge_name": str(activation_row.get("edge_name") or payload.edge_name or resolved_edge_id),
                            "customer_id": resolved_customer_id,
                            "license_id": resolved_license_id,
                            "edge_linked": True,
                        },
                        "users_access": {
                            "current_user": admin_username,
                        },
                    },
                    actor=f"edge_register_relink:{admin_username}",
                )
                telemetry_service.configure_from_bootstrap({"data": app_store.get_bootstrap(prefer_cloud_reads=False)})

                lic_rows = control_plane_store.list_licenses(tenant_id=tenant_id) or []
                lic = next((r for r in lic_rows if str(r.get("license_id") or "").strip() == resolved_license_id), {}) if resolved_license_id else {}
                lic_modules = control_plane_store.list_license_modules(license_id=resolved_license_id) if resolved_license_id else []
                license_payload = dict(lic or {})
                license_payload.setdefault("license_id", resolved_license_id)
                license_payload["modules"] = lic_modules

                return {
                    "ok": True,
                    "tenant_id": tenant_id,
                    "edge_id": resolved_edge_id,
                    "edge_name": str(activation_row.get("edge_name") or payload.edge_name or resolved_edge_id),
                    "customer_id": resolved_customer_id,
                    "license_id": resolved_license_id,
                    "license": license_payload,
                    "scope_incomplete": False,
                    "scope_warnings": [],
                    "cloud_user_sync_ok": True,
                    "cloud_user_sync_error": "",
                }
            except Exception:
                pass
        control_plane_store.audit(
            actor_type="device",
            actor_id=str(payload.edge_id or "edge"),
            tenant_id=get_current_tenant(),
            action="edge_link.register",
            outcome="error",
            correlation_id=request.headers.get("X-Correlation-Id", "") or request.headers.get("X-Request-Id", "") or "-",
            details={"edge_id": payload.edge_id, "error": str(exc)},
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/edge-link/local-finalize")
def edge_link_local_finalize(payload: EdgeLocalFinalizeRequest, request: Request) -> dict[str, Any]:
    # Track which step we're in so a downstream failure produces a useful
    # error message instead of the generic 'No item with that key' that
    # bubbles out of sqlite3.Row when a stale-schema column is missing.
    step = "init"
    try:
        tenant_id = normalize_tenant_id(str(payload.tenant_id or "default"))
        admin_username = str(payload.admin_username or "").strip() or "admin"
        # 2026-10-22: this used to fall back to the literal "admin" when the
        # field arrived blank. Activation then reported SUCCESS while creating
        # an account whose password nobody had been told: the operator typed
        # the password they meant, failed repeatedly, and the account locked
        # itself (HTTP 423 "temporarily locked after repeated failures").
        # Reported from a customer's new machine.
        #
        # It was also a quiet security hole - every edge activated with a blank
        # field shipped with a publicly known admin/admin - and because
        # upsert_user below OVERWRITES the password, re-activating an existing
        # edge silently RESET its admin password to "admin".
        #
        # Refusing is the safe answer: a caller that does not set a password
        # gets a named error instead of an account it cannot use.
        admin_password = str(payload.admin_password or "").strip()
        if not admin_password:
            raise ValueError("admin_password_required")
        edge_id = str(payload.edge_id or "").strip()
        edge_name = str(payload.edge_name or payload.edge_id or "").strip() or edge_id
        customer_id = str(payload.customer_id or "").strip()
        license_id = str(payload.license_id or "").strip()
        if not edge_id:
            raise ValueError("edge_id_missing_for_local_finalize")
        if not customer_id:
            raise ValueError("customer_id_missing_for_local_finalize")
        if not license_id:
            raise ValueError("license_id_missing_for_local_finalize")

        # Per-customer tenant guard (decided 2026-05-18): every customer
        # gets their own tenant slug 'tenant-<customer_id>'. If the cloud
        # bootstrap returned 'default' for a customer-scoped activation,
        # the portal hasn't been upgraded to per-customer tenancy yet and
        # finalizing the edge here would tag every write with 'default'
        # — which breaks Lite isolation between customers.
        expected_tenant = f"tenant-{customer_id}"
        if tenant_id == "default" and customer_id:
            raise ValueError(
                f"tenant_id_default_with_customer_id (got 'default', expected '{expected_tenant}'). "
                "Cloud portal is on an older build; apply the per-customer tenancy migration before activating."
            )

        # Materialize local control-plane scope so license-check can validate immediately.
        step = "upsert_customer"
        if customer_id:
            # 2026-10-20: this passed company_name=customer_id and
            # contact_email="" unconditionally, and upsert_customer REPLACES
            # the row. So re-activating an edge overwrote the company's name
            # with its raw id and BLANKED its contact address.
            #
            # That address is where a recovery code goes for every user in
            # the company who has none of their own, so activation was
            # quietly destroying the only way back in for those users. Same
            # shape as the four earlier blank-writes: a writer that was not
            # given a value wrote an empty one over a good one.
            #
            # Finalize does not carry these fields, so it must not claim to
            # know them: keep what is already there, and only fall back to
            # the id when the row is new.
            _existing = {}
            try:
                for _row in (control_plane_store.list_customers(
                        tenant_id=tenant_id) or []):
                    if str(_row.get("customer_id") or "") == customer_id:
                        _existing = _row
                        break
            except Exception:
                _existing = {}
            control_plane_store.upsert_customer(
                tenant_id=tenant_id,
                customer_id=customer_id,
                company_name=(str(_existing.get("company_name") or "").strip()
                              or customer_id),
                contact_email=str(_existing.get("contact_email") or "").strip(),
                status="active",
                metadata={"source": "edge_local_finalize"},
            )
        step = "upsert_license"
        if license_id:
            control_plane_store.upsert_license(
                tenant_id=tenant_id,
                license_id=license_id,
                customer_id=customer_id,
                plan_code=str(payload.license_plan_code or "standard"),
                status=str(payload.license_status or "active"),
                start_utc=str(payload.license_start_utc or ""),
                end_utc=str(payload.license_end_utc or ""),
                max_edges=max(0, int(payload.license_max_edges or 0)),
                max_users=max(0, int(payload.license_max_users or 0)),
                metadata={"source": "edge_local_finalize"},
                package_key=str(payload.license_package_key or ""),
                seats=payload.license_seats,
                limits=payload.license_limits,
            )
            if payload.license_modules:
                step = "set_license_modules"
                # Defensive normalisation: accept either dict rows
                # ({"module_key":..., "enabled":...}) or bare module-key
                # strings, since the cloud proxy path can return either
                # depending on which endpoint it hit. Without this,
                # set_license_modules can raise on a sqlite3.Row that
                # doesn't have a string key — producing the cryptic
                # "No item with that key" the user saw.
                normalized_modules: list[dict[str, Any]] = []
                for m in (payload.license_modules or []):
                    if isinstance(m, dict):
                        key = str(m.get("module_key") or m.get("key") or "").strip()
                        if not key: continue
                        normalized_modules.append({
                            "module_key": key,
                            "enabled": bool(m.get("enabled", True)),
                        })
                    elif isinstance(m, str) and m.strip():
                        normalized_modules.append({"module_key": m.strip(), "enabled": True})
                control_plane_store.set_license_modules(
                    license_id=license_id,
                    modules=normalized_modules,
                )
        step = "upsert_edge"
        if edge_id:
            control_plane_store.upsert_edge(
                tenant_id=tenant_id,
                edge_id=edge_id,
                edge_name=edge_name,
                customer_id=customer_id,
                site="",
                area="",
                equipment="",
                status="active",
                metadata={"source": "edge_local_finalize", "license_id": license_id},
            )

        # Ensure local auth store contains the edge admin for immediate login.
        step = "upsert_user"
        control_plane_store.upsert_user(
            tenant_id=tenant_id,
            customer_id=customer_id,
            username=admin_username,
            password=admin_password,
            role="admin",
            status="active",
            email="",
            mfa_enabled=False,
            modules=[],
            permissions={},
        )

        cloud_user_sync_ok = True
        cloud_user_sync_error = ""
        cloud_base = str(payload.cloud_api_url or "").strip().rstrip("/")
        if cloud_base and customer_id:
            try:
                cloud_user = str(
                    os.getenv("TRUSTNODE_CLOUD_AUTH_USER")
                    or "admin"
                ).strip()
                cloud_pass = str(
                    os.getenv("TRUSTNODE_CLOUD_AUTH_PASSWORD")
                    or "admin"
                ).strip()
                token = ""
                login_res = requests.post(
                    f"{cloud_base}/api/auth/login",
                    json={"username": cloud_user, "password": cloud_pass},
                    timeout=15,
                )
                if 200 <= login_res.status_code < 300:
                    body = login_res.json() if login_res.text else {}
                    token = str(body.get("access_token") or body.get("token") or "").strip()
                headers = {"Content-Type": "application/json"}
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                user_res = requests.post(
                    f"{cloud_base}/api/control-plane/users?tenant_id={requests.utils.quote(tenant_id, safe='')}",
                    json={
                        "customer_id": customer_id,
                        "username": admin_username,
                        "password": admin_password,
                        "role": "admin",
                        "status": "active",
                        "email": "",
                        "mfa_enabled": False,
                        "modules": [],
                        "permissions": {},
                    },
                    headers=headers,
                    timeout=20,
                )
                if user_res.status_code >= 400:
                    cloud_user_sync_ok = False
                    try:
                        cloud_user_sync_error = str((user_res.json() or {}).get("detail") or user_res.text or "").strip()
                    except Exception:
                        cloud_user_sync_error = str(user_res.text or "").strip()
            except Exception as exc:
                cloud_user_sync_ok = False
                cloud_user_sync_error = str(exc)

        existing = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
        users_access = existing.get("users_access") if isinstance(existing.get("users_access"), dict) else {}
        users = users_access.get("users") if isinstance(users_access.get("users"), list) else []
        next_users = []
        replaced = False
        for u in users:
            if not isinstance(u, dict):
                continue
            if str(u.get("username") or "").strip() == admin_username:
                next_users.append(
                    {
                        "username": admin_username,
                        "password": admin_password,
                        "role": "admin",
                        "permissions": u.get("permissions") or {},
                        "modules": u.get("modules") or [],
                        "tenant_id": tenant_id,
                    }
                )
                replaced = True
            else:
                next_users.append(dict(u))
        if not replaced:
            next_users.append(
                {
                    "username": admin_username,
                    "password": admin_password,
                    "role": "admin",
                    "permissions": {},
                    "modules": [],
                    "tenant_id": tenant_id,
                }
            )

        app_settings = dict((existing.get("app_settings") if isinstance(existing, dict) else {}) or {})
        app_settings["tenant_login_realm"] = tenant_id
        app_settings["tenant_id"] = tenant_id
        app_settings["edge_id"] = edge_id
        app_settings["edge_name"] = edge_name
        app_settings["customer_id"] = customer_id
        app_settings["license_id"] = license_id
        app_settings["edge_linked"] = True
        # edge_profile MUST carry linked_customer_id / linked_license_id so
        # the scoped writes (dashboard_configurations, alarms_setup, etc.)
        # land under the right scope key. Without these the scope key
        # collapses to 'tenant|-|edge|user' and the cloud mirror writes
        # to a row Lite can't filter back to a customer.
        existing_edge_profile = (
            (app_settings.get("edge_profile") or {})
            if isinstance(app_settings.get("edge_profile"), dict)
            else {}
        )
        app_settings["edge_profile"] = {
            "edge_id": edge_id,
            "edge_name": edge_name,
            "linked_customer_id": customer_id,
            "linked_license_id": license_id,
            "description": str(existing_edge_profile.get("description") or ""),
            "location": str(existing_edge_profile.get("location") or ""),
            "machine_group": str(existing_edge_profile.get("machine_group") or ""),
        }
        # 2026-07-15: persist the deployment endpoints into local app_settings so
        # the edge self-configures — no hardcoded URL, no operator input. Source
        # priority: the activation code's infrastructure (payload.infrastructure)
        # -> the control-plane store (resolved for this tenant) -> the legacy
        # cloud_api_url field. This is what makes "Re-check" work later: cloud_url
        # is populated here from the code, not from a literal in the app.
        infra = dict(payload.infrastructure or {})
        if not infra:
            try:
                infra = control_plane_store.resolve_infrastructure_endpoints(tenant_id=tenant_id) or {}
            except Exception:
                infra = {}
        eff_cloud = str(infra.get("cloud_api_url") or payload.cloud_api_url or "").strip().rstrip("/")
        if eff_cloud:
            app_settings["cloud_url"] = eff_cloud
            app_settings["cloud_api_url"] = eff_cloud
        if str(infra.get("supabase_url") or "").strip():
            app_settings["supabase_url"] = str(infra.get("supabase_url")).strip()
        if str(infra.get("ai_endpoint_url") or "").strip():
            app_settings["ai_endpoint_url"] = str(infra.get("ai_endpoint_url")).strip()
        # keep the full set under one key too, for future endpoints without new fields
        if infra:
            app_settings["infrastructure_endpoints"] = infra
        # 2026-10-22: the tenant-scoped credential the cloud minted for this
        # edge when the activation code was applied. cp_users_puller uses it
        # instead of the break-glass admin/admin that the cloud refuses from
        # the network, which is why portal users never reached a customer edge.
        _sync_token = str(getattr(payload, "sync_token", "") or "").strip()
        if _sync_token:
            app_settings["cloud_sync_token"] = _sync_token
        web_client = str(infra.get("web_client_url") or "").strip()
        if web_client:
            app_settings["tenant_web_client_url"] = web_client
        elif str(payload.primary_domain or "").strip():
            app_settings["tenant_web_client_url"] = f"https://{str(payload.primary_domain or '').strip()}"

        app_store.save_bootstrap(
            {
                "app_settings": app_settings,
                "users_access": {
                    "users": next_users,
                    "current_user": admin_username,
                },
            },
            actor=f"edge_local_finalize:{admin_username}",
        )
        telemetry_service.configure_from_bootstrap({"data": app_store.get_bootstrap(prefer_cloud_reads=False)})
        # Operator 2026-07-08: the edge is now LINKED with a real edge_id +
        # customer. Immediately (re)pull the Intelligence AI-endpoint config
        # from the portal so the AI assistant works right after activation
        # WITHOUT a restart (the boot pull may have run earlier while the edge
        # was still edge-01/unlinked). Fire-and-forget + guarded — never blocks
        # or breaks the finalize; no-op if the Intelligence module isn't present.
        try:
            from trustnode_intelligence.backend.refresh import pull_now as _intel_pull_now
            _intel_pull_now()
        except Exception:
            pass
        return {
            "ok": True,
            "tenant_id": tenant_id,
            "edge_id": edge_id,
            "cloud_user_sync_ok": cloud_user_sync_ok,
            "cloud_user_sync_error": cloud_user_sync_error,
        }
    except Exception as exc:
        # Include the step name so the next failure is diagnosable
        # without spelunking through this whole function. 'No item with
        # that key' from a deeper sqlite3.Row access used to surface
        # bare with no context.
        raise HTTPException(status_code=400, detail=f"{step}: {exc}") from exc


@router.post("/edge-link/unlink")
def edge_link_unlink(request: Request) -> dict[str, Any]:
    payload = _require_auth_payload(request)
    if not _is_admin(payload):
        raise HTTPException(status_code=403, detail="Admin role required")
    tenant_id = normalize_tenant_id(str(payload.get("tenant_id") or get_current_tenant()))
    bootstrap = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
    app_settings = dict(bootstrap.get("app_settings") or {})
    edge_id = str(app_settings.get("edge_id") or "").strip()
    if edge_id:
        # Mark linked edge inactive in control-plane metadata.
        try:
            edge_rows = control_plane_store.list_edges(tenant_id=tenant_id)
            current = next((r for r in edge_rows if str(r.get("edge_id") or "") == edge_id), None)
            if current:
                control_plane_store.upsert_edge(
                    tenant_id=tenant_id,
                    edge_id=edge_id,
                    edge_name=str(current.get("edge_name") or edge_id),
                    customer_id=str(current.get("customer_id") or ""),
                    site=str(current.get("site") or ""),
                    area=str(current.get("area") or ""),
                    equipment=str(current.get("equipment") or ""),
                    status="inactive",
                    metadata={"unlinked_utc": datetime.now(timezone.utc).isoformat()},
                )
        except Exception:
            pass
    reset_settings = {
        "tenant_login_realm": "",
        "tenant_id": "",
        "edge_id": "",
        "edge_name": "",
        "customer_id": "",
        "license_id": "",
        "edge_linked": False,
        "endpoint_mode": "local",
        "cloud_auto_sync_enabled": False,
    }
    # Save the reset settings — this is the only step that MUST succeed
    # for unlink to be considered complete. If save_bootstrap raises,
    # the local edge is still "linked" and we surface 500.
    try:
        app_store.save_bootstrap({"app_settings": reset_settings}, actor=f"edge_unlink:{payload.get('sub') or 'admin'}")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"unlink_save_failed: {exc}") from exc
    # Reconfigure telemetry + audit are best-effort. A failure here
    # (e.g. control_plane_store backed by an unreachable Supabase)
    # shouldn't keep the edge in a half-unlinked state — the local
    # bootstrap is already cleared.
    try:
        telemetry_service.configure_from_bootstrap({"data": app_store.get_bootstrap(prefer_cloud_reads=False)})
    except Exception:
        pass
    try:
        _audit(request, tenant_id=tenant_id, action="edge_link.unlink", outcome="ok", details={"edge_id": edge_id})
    except Exception:
        pass
    return {"ok": True, "tenant_id": tenant_id, "edge_id": edge_id}


@router.get("/edge-link/license-check")
def edge_link_license_check(request: Request, edge_id: str = "", tenant_id: str | None = None) -> dict[str, Any]:
    # Operator 2026-07-05: tenant resolution is AUTH-OPTIONAL. Authenticated
    # callers (portal admins, the local UI carrying a valid token) keep the
    # exact scoped behavior via _scoped_tenant. But this route is also called
    # PUBLICLY by the Edge process (which has no cloud JWT) so it can pull its
    # renewed license on "Re-check now" — for that path we must NOT 401 on the
    # missing token. Fall back to the requested tenant_id (or default) and let
    # check_edge_license gate on the edge_id having an active license, exactly
    # like the ai-endpoint route. Without this, _scoped_tenant threw 401, the
    # cloud hydrate failed, and a renewed license never reached the edge.
    try:
        tid = _scoped_tenant(request, tenant_id)
    except HTTPException:
        tid = normalize_tenant_id(tenant_id or "default")
    check_edge_id = str(edge_id or "").strip()
    if not check_edge_id:
        bootstrap = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
        app_settings = dict(bootstrap.get("app_settings") or {})
        check_edge_id = str(app_settings.get("edge_id") or "").strip()
    out = control_plane_store.check_edge_license(tenant_id=tid, edge_id=check_edge_id)
    resolved_tenant = str(out.get("resolved_tenant_id") or tid)

    # If local scope is stale/incomplete, hydrate from cloud control-plane authoritative source.
    # Operator 2026-07-06: track the cloud-sync outcome so the UI can tell the
    # operator WHY a re-check didn't unlock — "couldn't reach the license server"
    # (retry) vs "license genuinely expired" (renew in portal). Previously the
    # whole block was `except: pass`, so a network/timeout failure was invisible
    # and the button looked dead.
    _sync = {"attempted": False, "reachable": None, "error": None}
    try:
        bootstrap = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
        app_settings = dict(bootstrap.get("app_settings") or {})
        # 2026-07-15: resolve via the shared resolver (env -> app_settings ->
        # infrastructure_endpoints; NO hardcoded host). On this edge cloud_url
        # was populated from the activation code at link time, so re-check can
        # reach the portal and pull a renewed license. If genuinely unconfigured,
        # cloud_url is "" and _sync reports 'not configured' rather than looping.
        cloud_url = _resolve_cloud_control_plane_base(request).rstrip("/")
        should_try_cloud = bool(cloud_url and not _is_same_origin_as_request(cloud_url, request))
        linked_license_id = str(app_settings.get("license_id") or "").strip()
        linked_edge_id = str(app_settings.get("edge_id") or check_edge_id or "").strip()

        # Local first-aid for legacy links: if edge is linked but customer scope is missing,
        # recover customer from locally mirrored license row by linked license_id.
        if str(out.get("reason") or "") == "edge_customer_missing" and linked_license_id and linked_edge_id:
            tenant_candidates = []
            for cand in [
                str(app_settings.get("tenant_id") or "").strip(),
                resolved_tenant,
                tid,
                "default",
            ]:
                c = normalize_tenant_id(str(cand or "default"))
                if c and c not in tenant_candidates:
                    tenant_candidates.append(c)
            for cand_tenant in tenant_candidates:
                try:
                    lrows = control_plane_store.list_licenses(tenant_id=cand_tenant) or []
                    lrow = next(
                        (
                            r for r in lrows
                            if str((r or {}).get("license_id") or "").strip() == linked_license_id
                        ),
                        None,
                    )
                    c_customer = str((lrow or {}).get("customer_id") or "").strip()
                    if not c_customer:
                        continue
                    edge_rows = control_plane_store.list_edges(tenant_id=cand_tenant) or []
                    edge_match = next(
                        (
                            e for e in edge_rows
                            if str((e or {}).get("edge_id") or "").strip() == linked_edge_id
                        ),
                        None,
                    )
                    control_plane_store.upsert_edge(
                        tenant_id=cand_tenant,
                        edge_id=linked_edge_id,
                        edge_name=str((edge_match or {}).get("edge_name") or linked_edge_id),
                        customer_id=c_customer,
                        site=str((edge_match or {}).get("site") or ""),
                        area=str((edge_match or {}).get("area") or ""),
                        equipment=str((edge_match or {}).get("equipment") or ""),
                        status=str((edge_match or {}).get("status") or "active"),
                        metadata={
                            "source": "edge_license_check_local_customer_recovery",
                            "license_id": linked_license_id,
                        },
                    )
                    out = control_plane_store.check_edge_license(tenant_id=cand_tenant, edge_id=linked_edge_id)
                    resolved_tenant = str(out.get("resolved_tenant_id") or cand_tenant)
                    if bool(out.get("ok")):
                        break
                except Exception:
                    continue
        local_license = dict(out.get("license") or {}) if isinstance(out.get("license"), dict) else {}
        local_modules = local_license.get("modules") if isinstance(local_license, dict) else []
        local_license_id = str(local_license.get("license_id") or linked_license_id or "").strip()
        # Operator 2026-07-01: if the local mirror is missing modules that
        # exist in the catalog (e.g. batch_management, trustnode_intelligence
        # were added to the portal AFTER this edge cached its license), the
        # count is > 0 but incomplete. Treat that as stale so we hit the
        # cloud and refresh the mirror. Detected by comparing local module
        # count against the catalog count — anything smaller is stale.
        # Operator 2026-08-21: the old rule (local module count < catalog size)
        # made EVERY edge consider itself stale the moment a key was added to
        # the catalog and hammer the portal. Staleness is now age-based: the
        # mirror is refreshed when it was last verified more than 24 h ago
        # (or never), which is also what a renewed licence needs.
        local_modules_stale = False
        try:
            from datetime import datetime as _dt_cls, timezone as _tz
            _bs_stale = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
            _as_stale = _bs_stale.get("app_settings") if isinstance(_bs_stale.get("app_settings"), dict) else {}
            _last = str(_as_stale.get("license_last_verified_utc") or "").strip()
            if not _last:
                local_modules_stale = True
            else:
                _t = _dt_cls.fromisoformat(_last.replace("Z", "+00:00"))
                if _t.tzinfo is None:
                    _t = _t.replace(tzinfo=_tz.utc)
                local_modules_stale = (_dt_cls.now(_tz.utc) - _t).total_seconds() > 24 * 3600
        except Exception:
            local_modules_stale = True
        local_missing_details = (
            (not bool(out.get("ok")))
            or (not str(local_license.get("start_utc") or "").strip())
            or (not str(local_license.get("end_utc") or "").strip())
            or (not isinstance(local_modules, list))
            or (isinstance(local_modules, list) and len(local_modules) == 0)
            or local_modules_stale
        )
        if should_try_cloud and local_missing_details:
            _sync["attempted"] = True
            fwd_headers: dict[str, str] = {}
            auth = str(request.headers.get("authorization") or "").strip()
            if auth:
                fwd_headers["Authorization"] = auth
            if resolved_tenant:
                fwd_headers["X-Tenant-Id"] = resolved_tenant

            def _cloud_get(url: str, *, timeout: int = 8) -> requests.Response:
                # Operator 2026-07-06 (RE-CHECK ROBUSTNESS): the portal's
                # license-check route can COLD-START on the first hit after idle
                # and time out, then serve fine on retry (reproduced: HTTP 000
                # once, then 200 in 0.6s). A single shot that fails made the edge
                # silently keep its stale/expired license and the "Re-check"
                # button look dead. Retry a few times on connection/timeout errors
                # with a short backoff so a cold start self-heals.
                last_exc: Exception | None = None
                resp = None
                for _attempt in range(3):
                    try:
                        resp = requests.get(url, timeout=timeout, headers=fwd_headers or None)
                        break
                    except (requests.ConnectionError, requests.Timeout) as _e:
                        last_exc = _e
                        try:
                            import time as _t
                            _t.sleep(0.6 * (_attempt + 1))
                        except Exception:
                            pass
                if resp is None:
                    # All attempts failed to connect — re-raise so the caller's
                    # try/except records it as a reachability failure (surfaced
                    # to the UI), rather than silently returning stale data.
                    raise (last_exc or requests.ConnectionError(f"cloud unreachable: {url}"))
                if resp.status_code != 401:
                    return resp
                # Local JWT may not match cloud JWT secret; obtain cloud token and retry.
                try:
                    cloud_user = str(
                        os.getenv("TRUSTNODE_CLOUD_AUTH_USER")
                        or app_settings.get("cloud_auth_user")
                        or "admin"
                    ).strip()
                    cloud_pass = str(
                        os.getenv("TRUSTNODE_CLOUD_AUTH_PASSWORD")
                        or app_settings.get("cloud_auth_password")
                        or "admin"
                    ).strip()
                    if not cloud_user or not cloud_pass:
                        return resp
                    login = requests.post(
                        f"{cloud_url}/api/auth/login",
                        json={"username": cloud_user, "password": cloud_pass},
                        timeout=timeout,
                    )
                    if login.status_code >= 400:
                        return resp
                    body = login.json() if login.content else {}
                    token = str(body.get("access_token") or body.get("token") or "").strip()
                    if not token:
                        return resp
                    retry_headers = dict(fwd_headers or {})
                    retry_headers["Authorization"] = f"Bearer {token}"
                    return requests.get(url, timeout=timeout, headers=retry_headers)
                except Exception:
                    return resp

            # First try the dedicated cloud license-check by edge_id.
            params = []
            if check_edge_id:
                params.append(f"edge_id={requests.utils.quote(str(check_edge_id), safe='')}")
            if resolved_tenant:
                params.append(f"tenant_id={requests.utils.quote(str(resolved_tenant), safe='')}")
            qs = f"?{'&'.join(params)}" if params else ""
            url = f"{cloud_url}/api/control-plane/edge-link/license-check{qs}"
            r = _cloud_get(url, timeout=8)
            _sync["reachable"] = True  # got an HTTP response (any status)
            if r.status_code < 400:
                cloud = r.json() if r.content else {}
                if isinstance(cloud, dict):
                    cloud_ok = bool(cloud.get("ok"))
                    cloud_license = cloud.get("license") if isinstance(cloud.get("license"), dict) else {}
                    cloud_modules = cloud_license.get("modules") if isinstance(cloud_license, dict) else []
                    if cloud_ok or (isinstance(cloud_modules, list) and cloud_modules):
                        # Mirror authoritative cloud license scope locally.
                        c_tenant = normalize_tenant_id(str(cloud.get("tenant_id") or resolved_tenant or tid))
                        c_edge = cloud.get("edge") if isinstance(cloud.get("edge"), dict) else {}
                        c_edge_id = str(c_edge.get("edge_id") or check_edge_id or "").strip()
                        c_customer = str(c_edge.get("customer_id") or "").strip()
                        c_license_id = str(cloud_license.get("license_id") or "").strip()
                        if c_customer:
                            control_plane_store.upsert_customer(
                                tenant_id=c_tenant,
                                customer_id=c_customer,
                                company_name=c_customer,
                                contact_email="",
                                status="active",
                                metadata={"source": "cloud_license_check_hydrate"},
                            )
                        if c_license_id:
                            control_plane_store.upsert_license(
                                tenant_id=c_tenant,
                                license_id=c_license_id,
                                customer_id=c_customer,
                                plan_code=str(cloud_license.get("plan_code") or "standard"),
                                status=str(cloud_license.get("status") or "active"),
                                start_utc=str(cloud_license.get("start_utc") or ""),
                                end_utc=str(cloud_license.get("end_utc") or ""),
                                max_edges=max(0, int(cloud_license.get("max_edges") or 0)),
                                max_users=max(0, int(cloud_license.get("max_users") or 0)),
                                metadata={"source": "cloud_license_check_hydrate"},
                            )
                            if isinstance(cloud_modules, list):
                                control_plane_store.set_license_modules(
                                    license_id=c_license_id,
                                    modules=list(cloud_modules or []),
                                )
                        if c_edge_id:
                            control_plane_store.upsert_edge(
                                tenant_id=c_tenant,
                                edge_id=c_edge_id,
                                edge_name=str(c_edge.get("edge_name") or c_edge_id),
                                customer_id=c_customer,
                                site=str(c_edge.get("site") or ""),
                                area=str(c_edge.get("area") or ""),
                                equipment=str(c_edge.get("equipment") or ""),
                                status=str(c_edge.get("status") or "active"),
                                metadata={"source": "cloud_license_check_hydrate", "license_id": c_license_id},
                            )
                        out = control_plane_store.check_edge_license(tenant_id=c_tenant, edge_id=c_edge_id or check_edge_id)
                        resolved_tenant = str(out.get("resolved_tenant_id") or c_tenant)
                        # Operator 2026-06-30: the cloud response carries
                        # module_configs (per-module settings injected by
                        # the VPS portal enrichment block, e.g. the AI
                        # Endpoint config). The local check_edge_license
                        # above doesn't store module_configs (cp_license_modules
                        # has no column for per-module JSON), so without
                        # this step the AI endpoint URL/model/token never
                        # reach the Edge. Copy them onto the local `out`.
                        try:
                            cloud_mc = cloud_license.get("module_configs") if isinstance(cloud_license, dict) else None
                            if isinstance(cloud_mc, dict) and cloud_mc and isinstance(out.get("license"), dict):
                                out["license"]["module_configs"] = dict(cloud_mc)
                        except Exception:
                            pass

            # Last-mile recovery for legacy scopes: if still missing details, hydrate directly
            # from cloud license endpoints using known license_id from local state.
            post_license = dict(out.get("license") or {}) if isinstance(out.get("license"), dict) else {}
            post_modules = post_license.get("modules") if isinstance(post_license, dict) else []
            still_missing = (
                (not bool(out.get("ok")))
                or (not str(post_license.get("start_utc") or "").strip())
                or (not str(post_license.get("end_utc") or "").strip())
                or (not isinstance(post_modules, list))
                or (isinstance(post_modules, list) and len(post_modules) == 0)
            )
            recover_license_id = str(post_license.get("license_id") or local_license_id or "").strip()
            if still_missing and recover_license_id:
                lic_list_url = f"{cloud_url}/api/control-plane/licenses?tenant_id={requests.utils.quote(str(resolved_tenant or tid), safe='')}"
                mod_url = f"{cloud_url}/api/control-plane/licenses/{requests.utils.quote(recover_license_id, safe='')}/modules"
                lic_res = _cloud_get(lic_list_url, timeout=8)
                mod_res = _cloud_get(mod_url, timeout=8)
                if lic_res.status_code < 400:
                    lic_payload = lic_res.json() if lic_res.content else {}
                    rows = lic_payload.get("rows") if isinstance(lic_payload, dict) and isinstance(lic_payload.get("rows"), list) else []
                    cloud_license = next(
                        (
                            r for r in rows
                            if str((r or {}).get("license_id") or "").strip() == recover_license_id
                        ),
                        {},
                    )
                    cloud_modules = []
                    if mod_res.status_code < 400:
                        mod_payload = mod_res.json() if mod_res.content else {}
                        if isinstance(mod_payload, dict) and isinstance(mod_payload.get("rows"), list):
                            cloud_modules = list(mod_payload.get("rows") or [])
                    if isinstance(cloud_license, dict) and cloud_license:
                        c_tenant = normalize_tenant_id(str(cloud_license.get("tenant_id") or resolved_tenant or tid))
                        c_customer = str(cloud_license.get("customer_id") or "").strip()
                        if c_customer:
                            control_plane_store.upsert_customer(
                                tenant_id=c_tenant,
                                customer_id=c_customer,
                                company_name=c_customer,
                                contact_email="",
                                status="active",
                                metadata={"source": "cloud_license_direct_hydrate"},
                            )
                        control_plane_store.upsert_license(
                            tenant_id=c_tenant,
                            license_id=str(cloud_license.get("license_id") or recover_license_id),
                            customer_id=c_customer,
                            plan_code=str(cloud_license.get("plan_code") or "standard"),
                            status=str(cloud_license.get("status") or "active"),
                            start_utc=str(cloud_license.get("start_utc") or ""),
                            end_utc=str(cloud_license.get("end_utc") or ""),
                            max_edges=max(0, int(cloud_license.get("max_edges") or 0)),
                            max_users=max(0, int(cloud_license.get("max_users") or 0)),
                            metadata={"source": "cloud_license_direct_hydrate"},
                        )
                        if isinstance(cloud_modules, list) and cloud_modules:
                            control_plane_store.set_license_modules(
                                license_id=str(cloud_license.get("license_id") or recover_license_id),
                                modules=cloud_modules,
                            )
                        if check_edge_id and c_customer:
                            try:
                                existing_edge = control_plane_store.get_edge(tenant_id=c_tenant, edge_id=check_edge_id) or {}
                                control_plane_store.upsert_edge(
                                    tenant_id=c_tenant,
                                    edge_id=check_edge_id,
                                    edge_name=str(existing_edge.get("edge_name") or check_edge_id),
                                    customer_id=c_customer,
                                    site=str(existing_edge.get("site") or ""),
                                    area=str(existing_edge.get("area") or ""),
                                    equipment=str(existing_edge.get("equipment") or ""),
                                    status=str(existing_edge.get("status") or "active"),
                                    metadata={
                                        **(existing_edge.get("metadata") if isinstance(existing_edge.get("metadata"), dict) else {}),
                                        "license_id": str(cloud_license.get("license_id") or recover_license_id),
                                        "source": "cloud_license_direct_hydrate",
                                    },
                                )
                            except Exception:
                                pass
                        out = control_plane_store.check_edge_license(tenant_id=c_tenant, edge_id=check_edge_id)
                        resolved_tenant = str(out.get("resolved_tenant_id") or c_tenant)
    except (requests.ConnectionError, requests.Timeout) as _net_exc:
        # Reachability failure — record it so the UI can say "couldn't reach the
        # license server, retry" instead of silently showing the stale license.
        _sync["reachable"] = False
        _sync["error"] = f"{type(_net_exc).__name__}"
    except Exception as _other_exc:
        _sync["error"] = f"{type(_other_exc).__name__}"

    # Secondary recovery path for legacy/partial links:
    # resolve full license details by app_settings.license_id and persist locally.
    try:
        bootstrap = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
        app_settings = dict(bootstrap.get("app_settings") or {})
        linked_license_id = str(app_settings.get("license_id") or "").strip()
        linked_edge_id = str(app_settings.get("edge_id") or check_edge_id or "").strip()
        linked_tenant_id = normalize_tenant_id(str(app_settings.get("tenant_id") or resolved_tenant or tid))
        if linked_license_id and (
            not bool(out.get("ok"))
            or not str((out.get("license") or {}).get("start_utc") if isinstance(out.get("license"), dict) else "").strip()
            or not str((out.get("license") or {}).get("end_utc") if isinstance(out.get("license"), dict) else "").strip()
            or not isinstance(((out.get("license") or {}) if isinstance(out.get("license"), dict) else {}).get("modules"), list)
        ):
            # 2026-07-15: same resolver (no hardcoded host) for the secondary
            # recovery pull; cloud_url comes from the activation-delivered config.
            cloud_url = _resolve_cloud_control_plane_base(request).rstrip("/")
            if cloud_url and not _is_same_origin_as_request(cloud_url, request):
                auth = str(request.headers.get("authorization") or "").strip()
                fwd_headers: dict[str, str] = {"Content-Type": "application/json"}
                if auth:
                    fwd_headers["Authorization"] = auth
                def _cloud_get_recover(url: str, *, timeout: int = 15) -> requests.Response:
                    resp = requests.get(url, headers=fwd_headers, timeout=timeout)
                    if resp.status_code != 401:
                        return resp
                    try:
                        cloud_user = str(
                            os.getenv("TRUSTNODE_CLOUD_AUTH_USER")
                            or app_settings.get("cloud_auth_user")
                            or "admin"
                        ).strip()
                        cloud_pass = str(
                            os.getenv("TRUSTNODE_CLOUD_AUTH_PASSWORD")
                            or app_settings.get("cloud_auth_password")
                            or "admin"
                        ).strip()
                        if not cloud_user or not cloud_pass:
                            return resp
                        login = requests.post(
                            f"{cloud_url}/api/auth/login",
                            json={"username": cloud_user, "password": cloud_pass},
                            timeout=timeout,
                        )
                        if login.status_code >= 400:
                            return resp
                        body = login.json() if login.content else {}
                        token = str(body.get("access_token") or body.get("token") or "").strip()
                        if not token:
                            return resp
                        rh = dict(fwd_headers)
                        rh["Authorization"] = f"Bearer {token}"
                        return requests.get(url, headers=rh, timeout=timeout)
                    except Exception:
                        return resp
                tenant_candidates = []
                for cand in [linked_tenant_id, resolved_tenant, tid, "default"]:
                    c = normalize_tenant_id(str(cand or "default"))
                    if c and c not in tenant_candidates:
                        tenant_candidates.append(c)
                cloud_license: dict[str, Any] | None = None
                cloud_modules: list[dict[str, Any]] = []
                hit_tenant = linked_tenant_id
                for cand_tenant in tenant_candidates:
                    lr = _cloud_get_recover(
                        f"{cloud_url}/api/control-plane/licenses?tenant_id={requests.utils.quote(cand_tenant, safe='')}",
                        timeout=15,
                    )
                    if not (200 <= lr.status_code < 300):
                        continue
                    rows = (lr.json() or {}).get("rows") if lr.text else []
                    if not isinstance(rows, list):
                        continue
                    hit = next((r for r in rows if str((r or {}).get("license_id") or "").strip() == linked_license_id), None)
                    if isinstance(hit, dict):
                        cloud_license = dict(hit)
                        hit_tenant = cand_tenant
                        break
                if cloud_license:
                    mr = _cloud_get_recover(
                        f"{cloud_url}/api/control-plane/licenses/{requests.utils.quote(linked_license_id, safe='')}/modules",
                        timeout=15,
                    )
                    if 200 <= mr.status_code < 300:
                        mrows = (mr.json() or {}).get("rows") if mr.text else []
                        if isinstance(mrows, list):
                            cloud_modules = list(mrows)
                    resolved_customer = str(cloud_license.get("customer_id") or "").strip()
                    control_plane_store.upsert_license(
                        tenant_id=hit_tenant,
                        license_id=linked_license_id,
                        customer_id=resolved_customer,
                        plan_code=str(cloud_license.get("plan_code") or "standard"),
                        status=str(cloud_license.get("status") or "active"),
                        start_utc=str(cloud_license.get("start_utc") or ""),
                        end_utc=str(cloud_license.get("end_utc") or ""),
                        max_edges=max(0, int(cloud_license.get("max_edges") or 0)),
                        max_users=max(0, int(cloud_license.get("max_users") or 0)),
                        metadata={"source": "edge_license_check_linked_license_recovery"},
                    )
                    if cloud_modules:
                        control_plane_store.set_license_modules(
                            license_id=linked_license_id,
                            modules=cloud_modules,
                        )
                    if linked_edge_id:
                        edge_rows = control_plane_store.list_edges(tenant_id=hit_tenant) or []
                        edge_match = next((e for e in edge_rows if str(e.get("edge_id") or "").strip() == linked_edge_id), None)
                        if edge_match:
                            control_plane_store.upsert_edge(
                                tenant_id=hit_tenant,
                                edge_id=linked_edge_id,
                                edge_name=str(edge_match.get("edge_name") or linked_edge_id),
                                customer_id=resolved_customer or str(edge_match.get("customer_id") or "").strip(),
                                site=str(edge_match.get("site") or ""),
                                area=str(edge_match.get("area") or ""),
                                equipment=str(edge_match.get("equipment") or ""),
                                status=str(edge_match.get("status") or "active"),
                                metadata={"source": "edge_license_check_linked_license_recovery", "license_id": linked_license_id},
                            )
                    out = control_plane_store.check_edge_license(tenant_id=hit_tenant, edge_id=linked_edge_id or check_edge_id)
                    resolved_tenant = str(out.get("resolved_tenant_id") or hit_tenant)
    except Exception:
        pass

    resolved_edge_id = str(
        (
            (out.get("edge") or {}).get("edge_id")
            if isinstance(out.get("edge"), dict)
            else ""
        )
        or check_edge_id
        or ""
    ).strip()
    # Operator 2026-06-18: grandfather features the customer was already
    # running BEFORE the new license-module gate landed. On first boot
    # after the EXE upgrade, app_settings.grandfathered_modules captures
    # the currently-in-use connection/LAN feature keys. The frontend
    # treats these as licensed even if the license doesn't include them.
    grandfathered: list[str] = []
    try:
        bootstrap = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
        s = bootstrap.get("app_settings") or {}
        if isinstance(s, dict):
            existing = s.get("grandfathered_modules")
            if isinstance(existing, list):
                grandfathered = [str(k).strip().lower() for k in existing if str(k).strip()]
            else:
                # First-boot capture: any feature toggled on or running RIGHT NOW
                # gets grandfathered. Persist so next boots are stable.
                derived: list[str] = []
                from app.services import lan_socket as _lsock
                if _lsock.sharing_enabled(s):
                    derived.append("lan_access")
                conn = s.get("connections") if isinstance(s.get("connections"), dict) else {}
                if isinstance(conn.get("opcua"), dict) and bool(conn["opcua"].get("enabled")):
                    derived.append("opcua")
                if isinstance(conn.get("mqtt"), dict) and bool(conn["mqtt"].get("enabled")):
                    derived.append("mqtt")
                # Persist even if empty so the field exists (subsequent boots
                # skip the derivation branch and trust the persisted list).
                try:
                    s_new = dict(s)
                    s_new["grandfathered_modules"] = derived
                    app_store.upsert_domain("app_settings", s_new, actor="license_grandfather")
                    grandfathered = derived
                except Exception:
                    grandfathered = derived
    except Exception:
        pass
    # Operator 2026-06-30: enrich the license payload with module_configs
    # BEFORE signing, so the config travels whether the signing key is
    # present or not. This must run independently of the signing block
    # because some VPS deployments don't have the signing key configured
    # — without it, the previous version only attached module_configs
    # inside the signing branch, leaving plain (unsigned) license bundles
    # with empty module_configs.
    if isinstance(out.get("license"), dict):
        try:
            lic_pre = out["license"]
            enabled_keys = {
                str(m.get("module_key") or "").strip().lower()
                for m in (lic_pre.get("modules") or [])
                if isinstance(m, dict)
            }
            if "trustnode_intelligence" in enabled_keys:
                mc = dict(lic_pre.get("module_configs") or {})
                # Operator 2026-06-30 (bug fix): only inject local AI
                # Endpoint config when the upstream payload didn't
                # already carry one. This runs on BOTH the VPS portal
                # (where _load_ai_endpoint_config has the real OpenAI
                # config) AND on the customer's Edge (where the local
                # app_settings doesn't have ai_endpoint_config — only
                # the VPS does). Without this guard, the Edge would
                # overwrite the VPS-injected real config with its own
                # empty defaults during the relay.
                local_ai = _load_ai_endpoint_config()
                upstream_ti = mc.get("trustnode_intelligence") if isinstance(mc.get("trustnode_intelligence"), dict) else None
                upstream_has_real = bool(upstream_ti and str(upstream_ti.get("endpoint_url") or "").strip())
                local_has_real = bool(str(local_ai.get("endpoint_url") or "").strip())
                if local_has_real or not upstream_has_real:
                    # We are the authoritative source OR upstream had nothing.
                    mc["trustnode_intelligence"] = local_ai if local_has_real else (upstream_ti or local_ai)
                # else: upstream had a real config + we don't — preserve upstream.
                lic_pre["module_configs"] = mc
        except Exception as _mc_exc:
            logger.warning("module_configs enrichment failed: %s", _mc_exc)

    # 2026-07-15 (SELF-HEALING RE-HOST): attach the deployment's infrastructure
    # endpoints (resolved: per-tenant over global) to the license-check response.
    # The edge persists these on each re-check (see the persist block below), so a
    # re-hosted deployment propagates to every edge on its next routine re-check,
    # with NO re-activation.
    #
    # PERF (2026-07-15): resolve ONLY on the portal/cloud backend
    # (TRUSTNODE_CONTROL_PLANE_BACKEND=cloud), where the Supabase read is local to
    # the VPS. On the EDGE this backend IS the caller — resolving here would fire 2
    # extra Supabase round-trips over the customer's WAN on EVERY re-check (the
    # "Refreshing…" hang). The edge doesn't need to resolve: it receives the
    # `infrastructure` block from the PORTAL's response during cloud-hydrate and the
    # persist block below stores it. So skip the resolve when we're the edge.
    try:
        _bm = str(os.environ.get("TRUSTNODE_CONTROL_PLANE_BACKEND", "")).strip().lower()
        if _bm == "cloud":
            _infra_tenant = str(resolved_tenant or tid or "")
            _infra = control_plane_store.resolve_infrastructure_endpoints(tenant_id=_infra_tenant or None)
            if _infra:
                out["infrastructure"] = _infra
    except Exception:
        pass

    # Operator 2026-06-18: SIGN the license payload server-side IF this
    # backend is running on the dev portal VPS (TRUSTNODE_LICENSE_SIGNING_PRIVATE_PEM
    # env var present). The customer's tray then verifies the signature
    # on every boot with the bundled public key. No private key on the
    # customer machine, no forging.
    try:
        import os as _os
        private_pem_str = _os.environ.get("TRUSTNODE_LICENSE_SIGNING_PRIVATE_PEM", "").strip()
        if private_pem_str and isinstance(out.get("license"), dict):
            from app.services.license_signature import sign_license_payload
            lic = dict(out["license"])
            # Strip any old signature before re-signing so the canonical
            # payload reflects the current modules + dates.
            lic.pop("signature", None)
            try:
                # If license has no "modules" yet (sometimes it's a separate
                # query), attach the latest from the store so the signature
                # actually covers what the customer will see.
                mod_rows = control_plane_store.list_license_modules(
                    license_id=str(lic.get("license_id") or ""),
                )
                lic["modules"] = [m for m in (mod_rows or []) if m.get("enabled")]
            except Exception:
                pass
            out["license"] = sign_license_payload(lic, private_pem_str.encode("utf-8"))
    except Exception as _exc:
        logger.warning("license_signature: server-side signing failed: %s", _exc)

    # Operator 2026-06-30: persist the FRESH license bundle (modules +
    # module_configs) into the unscoped app_settings.license so
    # license_inspect and any bolt-on module's config reader (e.g.
    # trustnode_intelligence reading endpoint_url/model/auth_token) can
    # see the latest values without needing the scoped-doc overlay.
    # Runs regardless of signing status — module_configs travel with
    # or without a signature key on the VPS.
    try:
        _cloud_ok = bool(out.get("ok"))
        _lic_payload = out.get("license") if isinstance(out.get("license"), dict) else None
        _infra_payload = out.get("infrastructure") if isinstance(out.get("infrastructure"), dict) else None
        if (_cloud_ok and _lic_payload) or _infra_payload:
            _bs = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
            _s_persist = dict(_bs.get("app_settings") or {})
            if _cloud_ok and _lic_payload:
                _s_persist["license"] = dict(_lic_payload)
            # 2026-07-15 (SELF-HEALING RE-HOST): persist the deployment endpoints the
            # portal sent, so re-hosting propagates to this edge on its next re-check
            # with no re-activation. Mirrors edge_link_local_finalize's persistence.
            if _infra_payload:
                _eff_cloud = str(_infra_payload.get("cloud_api_url") or "").strip().rstrip("/")
                if _eff_cloud:
                    _s_persist["cloud_url"] = _eff_cloud
                    _s_persist["cloud_api_url"] = _eff_cloud
                if str(_infra_payload.get("supabase_url") or "").strip():
                    _s_persist["supabase_url"] = str(_infra_payload.get("supabase_url")).strip()
                if str(_infra_payload.get("ai_endpoint_url") or "").strip():
                    _s_persist["ai_endpoint_url"] = str(_infra_payload.get("ai_endpoint_url")).strip()
                if str(_infra_payload.get("web_client_url") or "").strip():
                    _s_persist["tenant_web_client_url"] = str(_infra_payload.get("web_client_url")).strip()
                _s_persist["infrastructure_endpoints"] = dict(_infra_payload)
            app_store.upsert_domain("app_settings", _s_persist, actor="license_check_persist")
            # Operator 2026-08-21 (Phase 3): keep the tier columns on the mirror row.
            try:
                control_plane_store.update_license_tier(
                    str(_lic_payload.get("license_id") or _s_persist.get("license_id") or ""),
                    package_key=str(_lic_payload.get("package_key") or ""),
                    limits=_lic_payload.get("limits") if isinstance(_lic_payload.get("limits"), dict) else {},
                )
            except Exception:
                pass
            # Invalidate the 30s cache so license_inspect re-reads now.
            try:
                from app.services import license_inspect as _li
                _li.invalidate_cache()
            except Exception:
                pass
    except Exception as _pexc:
        logger.warning("license bundle persist failed: %s", _pexc)

    # Now verify on the response — the tray does the same check on its
    # end with the bundled public key. Verifying here too gives the dev
    # portal a sanity check.
    sig_status = {"verified": False, "reason": "not checked"}
    try:
        from app.services.license_signature import verify_license_signature
        # The license dict lives at out["license"] when out["ok"] is True.
        license_payload = out.get("license") if isinstance(out.get("license"), dict) else None
        sig_status = verify_license_signature(license_payload)
        # Persist last successful verification for the offline-grace
        # window. Used by the UI to decide whether to keep features open
        # when the tray boots offline.
        if sig_status.get("verified"):
            try:
                bs = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
                s2 = dict(bs.get("app_settings") or {})
                from datetime import datetime, timezone
                s2["license_last_verified_utc"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                # Phase 3b: persist the latest signature status so the
                # license_gate has it without re-verifying.
                s2["license_signature_status"] = dict(sig_status)
                app_store.upsert_domain("app_settings", s2, actor="license_verifier")
            except Exception:
                pass
        else:
            # Phase 3c (operator 2026-06-18): TAMPER ALERT.
            # Signature was supplied but failed verification. Could be
            # someone editing the local SQLite to flip license flags,
            # someone moving a license file between machines, or a
            # corrupted boot. Either way it's an event the operator
            # MUST see in the logs.
            if sig_status.get("signature_present"):
                try:
                    from datetime import datetime, timezone
                    app_store.append_log_rows([{
                        "ts_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                        "level": "error",
                        "category": "license_tamper",
                        "message": f"License signature INVALID — reason={sig_status.get('reason') or 'unknown'}. "
                                   f"Premium modules locked until a valid license is re-issued.",
                        "gateway_id": "",
                        "gateway_name": "",
                        "device_name": "",
                        "database_name": "License",
                    }])
                except Exception:
                    pass
                # Also persist the bad status so license_gate can block writes.
                try:
                    bs = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
                    s2 = dict(bs.get("app_settings") or {})
                    s2["license_signature_status"] = dict(sig_status)
                    app_store.upsert_domain("app_settings", s2, actor="license_verifier")
                except Exception:
                    pass
    except Exception as exc:
        sig_status = {"verified": False, "reason": f"verifier error: {type(exc).__name__}"}

    # Operator 2026-07-06: tell the UI HOW the sync went so a failed re-check is
    # never a silent no-op. Three cases the frontend can message distinctly:
    #   - reachable False  -> "Couldn't reach the license server" (retry / offline)
    #   - reachable True but ok False & reason license_expired -> genuinely expired
    #   - ok True -> synced.
    _cloud_unreachable = (_sync.get("attempted") and _sync.get("reachable") is False)
    sync_status = {
        "attempted": bool(_sync.get("attempted")),
        "reachable": _sync.get("reachable"),
        "error": _sync.get("error"),
        "cloud_unreachable": bool(_cloud_unreachable),
    }
    return {
        "ok": bool(out.get("ok")),
        "tenant_id": resolved_tenant,
        "edge_id": resolved_edge_id,
        "grandfathered_modules": grandfathered,
        "license_signature": sig_status,
        "sync_status": sync_status,
        **out,
    }


# ---------------------------------------------------------------------------
# Dashboard profile management (portal admin)
# ---------------------------------------------------------------------------
#
# The portal needs to manage the dashboard_configurations rows that live in
# Supabase — operators sometimes accumulate stale profiles (renamed edges,
# deactivated users) that clutter the Lite picker. We talk to Supabase via
# PostgREST (HTTPS REST) using the service-role key instead of opening a
# direct Postgres connection, because the VPS hits Supabase's session
# pooler (port 5432) and intermittently times out under load. The rest of
# this router already uses the same HTTPS path for cp_* tables.
#
# The edge's local SQLite is also cleaned up so the next mirror reconcile
# won't resurrect the deleted row.

class _TrialStartPayload(BaseModel):
    edge_id: str = ""
    trial_kind: str = ""
    actor: str = ""
    metadata: dict[str, Any] = {}


@router.post("/edge-link/trial/start")
def edge_link_trial_start(request: Request, payload: _TrialStartPayload, tenant_id: str | None = None) -> dict[str, Any]:
    """Issue an emergency-trial grant for a license that has expired.

    The edge calls this when the operator clicks "Start 2-Hour Trial" or
    "Renew (1 Hour)". The cloud is authoritative: a fresh edge probe AFTER
    this call will see the trial as active and return ok=True so the UI
    unlocks. Each edge may use each trial kind ONCE per license; the
    control plane enforces that via the unique index on
    cp_trial_grants(license_id, edge_id, trial_kind).
    """
    tid = _scoped_tenant(request, tenant_id)
    eid = str(payload.edge_id or "").strip()
    if not eid:
        bootstrap = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
        app_settings = dict(bootstrap.get("app_settings") or {})
        eid = str(app_settings.get("edge_id") or "").strip()
    if not eid:
        return {"ok": False, "reason": "edge_id_required"}

    # Resolve the license_id from the current edge_license_check so the
    # operator can't accidentally start a trial against the wrong license.
    check = control_plane_store.check_edge_license(tenant_id=tid, edge_id=eid)
    lic = dict(check.get("license") or {}) if isinstance(check.get("license"), dict) else {}
    license_id = str(lic.get("license_id") or "").strip()
    if not license_id:
        return {"ok": False, "reason": "license_not_found"}
    actor = str(payload.actor or "").strip()
    if not actor:
        try:
            actor = str(request.state.user.get("username") or "") if hasattr(request, "state") and getattr(request.state, "user", None) else ""
        except Exception:
            actor = ""
    # Operator 2026-06-24: try the cloud as a BEST-EFFORT mirror, but
    # with a short timeout (3s) so a slow/unreachable portal can never
    # push the round-trip over the frontend's 12s AbortController
    # window. The local SQLite write below is the authoritative path
    # — machinery uptime trumps audit completeness; the cloud mirror
    # catches up via the existing sync worker.
    cloud_ok = False
    try:
        bootstrap = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
        app_settings = dict(bootstrap.get("app_settings") or {})
        # 2026-07-15: resolver (no hardcoded host) for the trial-start mirror too.
        cloud_url = _resolve_cloud_control_plane_base(request).rstrip("/")
        if cloud_url and not _is_same_origin_as_request(cloud_url, request):
            fwd_headers = {"X-Tenant-Id": tid, "Content-Type": "application/json"}
            auth = str(request.headers.get("authorization") or "").strip()
            if auth:
                fwd_headers["Authorization"] = auth
            cloud_body = {
                "edge_id": eid,
                "trial_kind": str(payload.trial_kind or "").strip(),
                "actor": actor or "edge_operator",
                "metadata": dict(payload.metadata or {}),
            }
            try:
                resp = requests.post(
                    f"{cloud_url}/api/control-plane/edge-link/trial/start",
                    json=cloud_body,
                    headers=fwd_headers,
                    timeout=3,
                )
                if resp.status_code < 400:
                    cloud_ok = True
                    try:
                        return resp.json()
                    except Exception:
                        pass
            except requests.exceptions.RequestException:
                # Network/timeout/connect error → fall through to local.
                cloud_ok = False
    except Exception:
        cloud_ok = False
    out = control_plane_store.start_trial(
        tenant_id=tid,
        license_id=license_id,
        edge_id=eid,
        trial_kind=str(payload.trial_kind or "").strip(),
        granted_by=actor or "edge_operator",
        source="edge_app" if not cloud_ok else "edge_app_cloud_fallback",
        metadata=dict(payload.metadata or {}),
    )
    if not out.get("ok"):
        return out
    # Audit trail for the portal.
    try:
        control_plane_store.audit(
            actor_type="edge_operator",
            actor_id=actor or "edge_operator",
            tenant_id=tid,
            action="trial_started",
            outcome="ok",
            correlation_id=eid,
            details={
                "license_id": license_id,
                "edge_id": eid,
                "trial_kind": str(payload.trial_kind or ""),
                "expires_utc": str((out.get("grant") or {}).get("expires_utc") or ""),
            },
        )
    except Exception:
        pass
    # Re-run the license check so the response carries the same shape
    # the edge already knows how to parse (`license`, `trial`,
    # `trial_eligibility`). The edge can store this verbatim as its
    # licenseSnapshot.
    refreshed = control_plane_store.check_edge_license(tenant_id=tid, edge_id=eid)
    refreshed["trial_grant"] = out.get("grant")
    return refreshed


@router.get("/edge-link/trial/history")
def edge_link_trial_history(request: Request, edge_id: str = "", license_id: str = "", tenant_id: str | None = None, limit: int = 200) -> dict[str, Any]:
    """List trial grants for the portal/edge UI. Operator sees their own
    edge's history; admin sees their whole tenant or filters by edge."""
    tid = _scoped_tenant(request, tenant_id)
    eid = str(edge_id or "").strip()
    lid = str(license_id or "").strip()
    rows = control_plane_store.list_trial_grants_for_tenant(
        tenant_id=tid,
        edge_id=eid or None,
        license_id=lid or None,
        limit=int(limit or 200),
    )
    return {"ok": True, "tenant_id": tid, "rows": rows}


def _supabase_rest_target() -> tuple[str, str, str] | None:
    """Return (url, service_key, schema) for Supabase PostgREST, or None
    when this backend isn't configured to talk to Supabase (e.g. an
    isolated edge without cloud credentials)."""
    base = str(os.environ.get("TRUSTNODE_SUPABASE_URL") or "").strip().rstrip("/")
    key = str(os.environ.get("TRUSTNODE_SUPABASE_SERVICE_KEY") or "").strip()
    if not base or not key:
        return None
    schema = str(os.environ.get("TRUSTNODE_CLOUD_DB_SCHEMA") or "public").strip() or "public"
    return base, key, schema


def _supabase_rest_headers(key: str, schema: str) -> dict[str, str]:
    return {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "Accept-Profile": schema,
        "Content-Profile": schema,
    }


@router.get("/dashboard-profiles")
def list_dashboard_profiles(request: Request, tenant_id: str | None = None) -> dict[str, Any]:
    """List dashboard_configurations rows from the Supabase mirror.
    Master admin sees all tenants; tenant admin sees only their tenant.
    Uses PostgREST so we never block on the Supabase Postgres pooler."""
    tid = _scoped_tenant(request, tenant_id)
    target = _supabase_rest_target()
    if not target:
        return {"ok": True, "tenant_id": tid, "rows": []}
    base, key, schema = target
    is_master = (tid == "default" and not (tenant_id or "").strip())
    # PostgREST query: select the columns we render + a JSON path expression
    # that lets us count widgets without round-tripping the whole payload.
    params: dict[str, str] = {
        "select": "tenant_id,scope_key,version,updated_utc,payload_json",
        "order": "updated_utc.desc",
    }
    if not is_master:
        params["tenant_id"] = f"eq.{tid}"
    url = f"{base}/rest/v1/dashboard_configurations"
    try:
        resp = requests.get(
            url,
            headers=_supabase_rest_headers(key, schema),
            params=params,
            timeout=8,
        )
    except requests.exceptions.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"cloud_query_failed: {exc}")
    if resp.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"cloud_query_failed: HTTP {resp.status_code} {resp.text[:200]}")
    try:
        data = resp.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"cloud_query_failed: {exc}")
    out: list[dict[str, Any]] = []
    for r in data or []:
        payload = r.get("payload_json") if isinstance(r, dict) else None
        widgets = []
        if isinstance(payload, dict):
            w = payload.get("widgets")
            if isinstance(w, list):
                widgets = w
        out.append({
            "tenant_id": str(r.get("tenant_id") or ""),
            "scope_key": str(r.get("scope_key") or ""),
            "version": int(r.get("version") or 0),
            "updated_utc": str(r.get("updated_utc") or ""),
            "widget_count": len(widgets),
        })
    return {"ok": True, "tenant_id": tid, "rows": out}


class DashboardProfileDeleteRequest(BaseModel):
    tenant_id: str = ""
    scope_key: str


@router.post("/dashboard-profiles/delete")
def delete_dashboard_profile(request: Request, payload: DashboardProfileDeleteRequest) -> dict[str, Any]:
    """Delete a dashboard profile row from the Supabase mirror, then drop
    the matching local row on the edge so the next mirror reconcile won't
    re-publish it. Master admin can delete any tenant; tenant admin only
    their own. Uses PostgREST (no Postgres pooler dependency)."""
    tid = _scoped_tenant(request, payload.tenant_id, require_admin_write=True)
    skey = str(payload.scope_key or "").strip()
    if not skey:
        raise HTTPException(status_code=400, detail="scope_key_required")
    target_tenant = str(payload.tenant_id or tid).strip() or tid
    cloud_deleted = 0
    target = _supabase_rest_target()
    if target:
        base, key, schema = target
        url = f"{base}/rest/v1/dashboard_configurations"
        try:
            resp = requests.delete(
                url,
                headers={**_supabase_rest_headers(key, schema), "Prefer": "return=representation"},
                params={
                    "tenant_id": f"eq.{target_tenant}",
                    "scope_key": f"eq.{skey}",
                },
                timeout=8,
            )
        except requests.exceptions.RequestException as exc:
            raise HTTPException(status_code=502, detail=f"cloud_delete_failed: {exc}")
        if resp.status_code >= 400:
            raise HTTPException(status_code=502, detail=f"cloud_delete_failed: HTTP {resp.status_code} {resp.text[:200]}")
        try:
            cloud_deleted = len(resp.json() or [])
        except Exception:
            cloud_deleted = 0
    # Local delete so the edge stops re-mirroring it. Best-effort.
    local_deleted = 0
    try:
        with app_store._lock:
            with app_store._connect() as conn:
                result = conn.execute(
                    "DELETE FROM config_documents_scoped WHERE scope_key = ? AND domain = ?",
                    (skey, "dashboard_configurations"),
                )
                local_deleted = int(result.rowcount or 0)
    except Exception:
        pass
    _audit(
        request,
        tenant_id=target_tenant,
        action="dashboard_profile.delete",
        outcome="ok" if (cloud_deleted or local_deleted) else "not_found",
        details={"scope_key": skey, "cloud_deleted": cloud_deleted, "local_deleted": local_deleted},
    )
    return {
        "ok": True,
        "tenant_id": target_tenant,
        "scope_key": skey,
        "cloud_deleted": cloud_deleted,
        "local_deleted": local_deleted,
    }
