"""Where credentials live, and when the cloud is reachable at all.

2026-12-09, owner's design: "I don't want any login and credentials to be
managed by the VPS or locally, everything is to be managed by Supabase
database, auth and recovery, for both admin access to the portal ... and
customer users ... the VPS is only hosting our app ... the cloud services
should only be available if a cloud database is configured in the edge and
if the license is loaded."

Two predicates, one module, so every surface asks the same question:

* ``portal_mode()`` - this process IS the portal: its control plane is the
  cloud (``control_plane_target`` resolves to ``cloud``). Then Supabase Auth
  is the only password store, the control-plane rows carry role and tenant,
  and nothing on the host verifies or stores a password.
* ``edge_cloud_services_enabled()`` - this process is an edge that may talk
  to the cloud at all: a cloud database target is configured AND a licence
  is loaded. Until both are true the Lite user mirror, the users puller,
  recovery codes and the Supabase login check make no request.

Activation and the local edge-link endpoint are NOT behind the edge gate:
they are how a licence arrives on a fresh machine (CLAUDE.md section 7).
"""
from __future__ import annotations

import os
from typing import Tuple


def portal_mode() -> bool:
    """True when the control plane of this process is the cloud."""
    try:
        from app.services import control_plane_target as _t
        return str(_t.backend() or "").strip().lower() == "cloud"
    except Exception:
        return str(os.environ.get("TRUSTNODE_CONTROL_PLANE_BACKEND", "") or "").strip().lower() == "cloud"


def _license_loaded() -> bool:
    try:
        from app.services.license_inspect import get_license_summary
        return bool(str((get_license_summary() or {}).get("package_key") or "").strip())
    except Exception:
        return False


def _cloud_database_configured() -> bool:
    try:
        from app.state import app_store
        return bool(app_store._get_cloud_database_target())   # noqa: SLF001 - the one resolver the routing uses
    except Exception:
        return False


def _activation_endpoints_present() -> bool:
    """The Supabase URL and anon key an activation code delivered
    (section 7): the cloud a customer edge was activated INTO. An edge that
    has them has a cloud to ask for a recovery code even before a customer
    data database is configured (the 2026-10-22 rule, kept)."""
    try:
        from app.state import app_store
        settings = app_store.get_domain_scoped_fast("app_settings") or {}
        infra = settings.get("infrastructure_endpoints") if isinstance(settings, dict) else None
        return bool(isinstance(infra, dict) and str(infra.get("supabase_url") or "").strip()
                    and str(infra.get("supabase_anon_key") or "").strip())
    except Exception:
        return False


def edge_cloud_services_enabled() -> Tuple[bool, str]:
    """(enabled, reason). On the portal always enabled. On an edge: a
    licence loaded AND a cloud to talk to - a cloud database target, or the
    Supabase endpoints activation delivered."""
    if portal_mode():
        return True, "portal"
    if not _license_loaded():
        return False, "no_license"
    if not (_cloud_database_configured() or _activation_endpoints_present()):
        return False, "no_cloud_database"
    return True, "ok"


def cloud_services_enabled() -> bool:
    return edge_cloud_services_enabled()[0]
