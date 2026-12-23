"""2.68.20: data protection - record of processing activities (Art. 30 GDPR) for the data protection officer.

Two parts:
- what the admin fills in (controller, data protection officer, purposes, legal basis, recipients, own sections ...),
  stored in the setting "privacy_record" (JSON), and
- what POCKET KNIFE knows itself and fills in live: which personal data it keeps (depending on the functions that
  are switched on and the modules of the scan profiles), retention periods from the settings, where data is stored,
  connections to the outside, technical and organisational measures.
The UI builds the document from both (printable, downloadable as HTML). Only counts and switches here - never
contents of the inventory.
"""
import json

from . import config, db, util

TEXT_FIELDS = {  # key: max length
    "controller_name": 300, "controller_address": 1000, "controller_contact": 500, "controller_rep": 500,
    "dpo_name": 300, "dpo_contact": 500, "it_name": 300, "it_contact": 500,
    "title": 300, "purposes": 4000, "legal_basis": 4000, "subjects": 4000, "recipients": 4000, "transfer": 2000,
    "toms_extra": 6000, "codetermination": 2000, "notes": 6000,
}
MAX_EXTRA = 30
# scan modules that (can) contain personal data - for the document
PERSONAL_MODULES = ("computer", "applications", "environment", "local_groups", "local_users", "printers", "processes",
                    "tasks", "disk_usage", "active_directory")


def load():
    try:
        r = json.loads(db.setting_raw("privacy_record") or "{}")
    except (TypeError, ValueError):
        r = {}
    return r if isinstance(r, dict) else {}


def clean(data):
    """Only known fields, strings, limited lengths; own sections: title + text."""
    if not isinstance(data, dict):
        raise ValueError("Ungültige Angaben")
    out: dict = {}
    for k, n in TEXT_FIELDS.items():
        v = data.get(k)
        if v is None:
            continue
        v = str(v).replace("\r\n", "\n").strip()
        if len(v) > n:
            raise ValueError(f"Zu lang: {k} (höchstens {n} Zeichen)")
        if v:
            out[k] = v
    extra = data.get("extra") or []
    if not isinstance(extra, list) or len(extra) > MAX_EXTRA:
        raise ValueError(f"Höchstens {MAX_EXTRA} eigene Abschnitte")
    ex = []
    for x in extra:
        if not isinstance(x, dict):
            raise ValueError("Ungültiger Abschnitt")
        t, b = str(x.get("title") or "").strip(), str(x.get("text") or "").replace("\r\n", "\n").strip()
        if len(t) > 300 or len(b) > 8000:
            raise ValueError("Abschnitt zu lang")
        if t or b:
            ex.append({"title": t, "text": b})
    if ex:
        out["extra"] = ex
    return out


def save(data, user):
    r = clean(data)
    r["updated"] = util.now()
    r["updated_by"] = str((user or {}).get("username") or "")[:200]
    db.set_setting("privacy_record", json.dumps(r, ensure_ascii=False))
    return r


def _modules_in_use():
    """Scan modules of all scan profiles (an empty list = all modules)."""
    from . import inventory, profiles
    used = set()
    for p in profiles.all_profiles():
        mods = p.get("modules") or []
        used |= set(mods) if mods else set(inventory.MODULE_ORDER)
    return [m for m in inventory.MODULE_ORDER if m in used]


def facts():
    """What POCKET KNIFE fills in itself (switches, periods, counts)."""
    from . import inventory
    s = db.setting
    mods = _modules_in_use()
    https = bool(config.HTTPS)
    return {
        "version": config.VERSION,
        "now": util.now(),
        "counts": {
            "computers": db.val("SELECT COUNT(*) FROM computers", default=0),
            "tenants": db.val("SELECT COUNT(*) FROM tenants", default=0),
            "kiosk_requests": db.val("SELECT COUNT(*) FROM kiosk_requests", default=0),
            "log_entries": db.val("SELECT COUNT(*) FROM logs", default=0),
        },
        "modules": [{"key": m, "label": inventory.MODULES[m][0], "personal": m in PERSONAL_MODULES} for m in mods],
        "retention": {
            "log": s("log_retention_days"), "scan_log": s("scan_log_retention_days"),
            "deployments": s("deployment_retention_days"), "software_changes": s("software_changes_retention_days"),
            "session_idle_minutes": s("session_idle_minutes"), "remote_idle_minutes": s("remote_idle_minutes"),
        },
        "backup": {"enabled": bool(s("backup_enabled")), "keep": s("backup_keep")},
        "features": {
            "ad_sync": bool(s("ad_auto_sync")), "kiosk": bool(s("kiosk_enabled")), "toast": bool(s("toast_enabled")),
            "remote": True, "remote_sso": bool(s("remote_sso")), "mail": db.setting_raw("mail_enabled") == "1",
            "update_check": bool(s("update_check_enabled")), "winget": bool(s("winget_auto_refresh")),
            "winget_cache": bool(s("winget_cache_auto")), "stage": bool(s("inuse_stage")), "https": https,
        },
    }


def summary():
    """For the diagnostic package: which parts are filled in (yes/no), never the contents."""
    r = load()
    return {"filled": sorted(k for k in TEXT_FIELDS if r.get(k)), "extra_sections": len(r.get("extra") or []),
            "updated": r.get("updated") or None}
