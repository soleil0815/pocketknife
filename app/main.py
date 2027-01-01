"""POCKET KNIFE - web API and delivery of the user interface."""
import base64
import json
import secrets
import shutil
import sqlite3
import re
import os
import threading
import time
import urllib.parse
from contextlib import asynccontextmanager

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from . import (access, backup, cfgexport, dashboard, health, inuse, labels, labelprint, recent, gphistory, clientfiles, loadstats, integrity, kiosk, news, pkgexport, repoedit, repofiles, sso, customreports, mailer, notify, diskusage, kerberos, presence, tls, actions, ad, auth, guard, profiles, remote_desktop, scanners, tools, uninstall, collections_, config, db, deploy, inventory, pklog, remote, reports, scheduler,
               schedules, steps, util, winget, wingetcache)


@asynccontextmanager
async def lifespan(_app):
    kerberos.setup()
    try:
        backup.before_update()  # back up the state before the update, before migrations run
    except Exception as e:  # pragma: no cover
        print(f"Sicherung vor dem Update: {e}", flush=True)
    db.init()
    backup.mark_version()
    try:
        from . import diagnostics
        diagnostics.record_start()  # version history for the diagnostics package
    except Exception as e:  # pragma: no cover
        print(f"Versionsgeschichte: {e}", flush=True)
    pklog.setup()
    pklog.info("system", f"{config.APP_NAME} {config.VERSION} gestartet.")
    if not config.ldap_configured():
        pklog.warn("system", "LDAP/Dienstkonto nicht vollständig konfiguriert – Anmeldung nur per Notfallzugang möglich.")
    if config.BREAKGLASS_USER and config.BREAKGLASS_PASSWORD and len(config.BREAKGLASS_PASSWORD) < 16:
        # Audit 2.29: the emergency access is not subject to AD lockout - a short password is easy to guess
        pklog.warn("system", "Das Kennwort des Notfallzugangs (PK_BREAKGLASS_PASSWORD) ist kürzer als 16 Zeichen – bitte ein "
                             "langes, zufälliges Kennwort setzen und die Benachrichtigung „Notfallzugang benutzt“ einschalten.")
    try:
        if auth.end_breakglass_sessions():
            pklog.info("auth", "Sitzungen des Notfallzugangs beim Start beendet – bitte erneut anmelden.")
    except Exception as e:  # noqa: BLE001
        pklog.warn("auth", f"Sitzungen des Notfallzugangs nicht beendet: {e}")
    tools.init()
    try:  # 2.55.2: registry scanners in the Windows form (HKEY_LOCAL_MACHINE\...)
        scanners.migrate()
    except Exception as e:  # noqa: BLE001
        pklog.warn("system", f"Registry-Pfade der eigenen Scanner nicht umgestellt: {e}")
    uninstall.init()
    wingetcache.init()
    try:  # 2.44.2: repair extras that 2.41.3 blew up (every computer query read them)
        if inventory.repair_extras():
            db.ex("PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception as e:  # noqa: BLE001
        pklog.warn("system", f"Zusatzdaten nicht bereinigt: {e}")
    if not db.val("SELECT value FROM settings WHERE key='integrity_off_2640'"):
        # 2.64.0: break check only for packages switched on - old results of the others are not shown any more
        # (once; 2.64.2: afterwards the presence check stores "files missing" for them)
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('integrity_off_2640', '1')")
        db.ex("""UPDATE packages SET integrity='{"state": "off", "issues": [], "total": 0}'
                 WHERE COALESCE(integrity_check, 0) = 0 AND COALESCE(json_extract(integrity, '$.state'), '') NOT IN ('', 'off')
                   AND json_extract(integrity, '$.light') IS NULL""")
    if not db.val("SELECT value FROM settings WHERE key='upload_types_2633'"):
        # 2.63.3: the standard upload types are fixed now - the setting keeps only the additional ones
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('upload_types_2633', '1')")
        cur = repofiles.extra_types("repo_upload_types")
        db.set_setting("repo_upload_types", ",".join(x for x in dict.fromkeys(cur) if x not in set(repofiles.UPLOAD_TYPES)))
    winget.load()
    if winget.status()["loaded"] and not db.val("SELECT value FROM settings WHERE key='msix_rematch_2412'"):
        # 2.41.2: MSIX entries only via package family name - correct the assignments once (e.g. "Notepad++" 1.0.0.0)
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('msix_rematch_2412', '1')")
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('flavour_rematch_2632', '1')")
        scheduler.run_now("rematch")
    elif winget.status()["loaded"] and not db.val("SELECT value FROM settings WHERE key='flavour_rematch_2632'"):
        # 2.63.2: programs offered once per installer type (Google.Chrome / Google.Chrome.EXE) are now matched reliably
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('flavour_rematch_2632', '1')")
        scheduler.run_now("rematch")
    if winget.status()["loaded"] and db.val("SELECT value FROM settings WHERE key='winget_rematch_version'") != config.VERSION:
        # 2.68.4: after every update the inventory is matched once more with the new rules (2.68.3: Git stayed
        # "nicht eindeutig" until the next index update or scan) - in the background, the start is not delayed
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('winget_rematch_version', ?)", (config.VERSION,))
        scheduler.run_now("rematch")
    deploy.recover()
    if config.HTTPS:
        tls.startup_check()
    scheduler.start()
    import threading as _th
    _th.Thread(target=_repo_startup, name="pk-repo-start", daemon=True).start()
    yield


def _repo_startup():
    """After start in the background: create tenant folders, clean up old uploads, backfill markers."""
    for fn in (repofiles.ensure_all_tenant_folders, repofiles.cleanup_uploads, repofiles.backfill):
        try:
            fn()
        except Exception as e:  # pragma: no cover
            pklog.warn("repo", f"Start: {getattr(fn, '__name__', fn)}: {e}")


app = FastAPI(title=config.APP_NAME, version=config.VERSION, lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)

CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; "
       "font-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
PREVIEW_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'; sandbox"


class _TooBig(Exception):
    pass


class BodyLimit:
    """Limit the size of requests (before reading - also without login, e.g. /api/login).
    Uploads have their own, larger limits and check on their own too."""
    DEFAULT = 2 * 1024 * 1024
    LARGE = (("/api/computers/", "/files/upload", 2 * 1024 ** 3 + 1024 * 1024), ("/api/winget/upload", "", 310 * 1024 * 1024),
             ("/api/tls/", "", 20 * 1024 * 1024), ("/api/packages", "", 20 * 1024 * 1024),
             ("/api/repository/upload/", "", 9 * 1024 * 1024))  # one upload chunk (repofiles.CHUNK = 8 MB)

    def __init__(self, app):
        self.app = app

    def _limit(self, path):
        for prefix, suffix, lim in self.LARGE:
            if path.startswith(prefix) and path.endswith(suffix):
                return lim
        return self.DEFAULT

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = self._limit(scope.get("path", ""))
        for k, v in scope.get("headers") or []:
            if k == b"content-length" and v.isdigit() and int(v) > limit:
                return await self._reject(send, limit)
        seen = 0
        too_big = False

        async def recv():
            nonlocal seen, too_big
            msg = await receive()
            if msg["type"] == "http.request":
                seen += len(msg.get("body") or b"")
                if seen > limit:
                    too_big = True
                    raise _TooBig()
            return msg
        try:
            await self.app(scope, recv, send)
        except _TooBig:
            return await self._reject(send, limit)

    @staticmethod
    async def _reject(send, limit):
        body = json.dumps({"detail": f"Anfrage zu groß (höchstens {limit // 1048576} MB)."}).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


app.add_middleware(BodyLimit)


PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=(), payment=(), usb=(), fullscreen=(self)"


@app.middleware("http")
async def security(request: Request, call_next):
    if request.url.path.startswith("/api/"):
        loadstats.request(request.url.path)  # 2.31: which requests arrived during a load peak
    if request.url.path.startswith("/api/") and request.method not in ("GET", "HEAD", "OPTIONS"):
        if request.headers.get("x-pk-request") != "1":
            return JSONResponse({"detail": "CSRF-Prüfung fehlgeschlagen"}, status_code=403)
    t_req = time.perf_counter()
    resp = await call_next(request)
    if request.url.path.startswith("/api/"):  # 2.44.4: duration per path (diagnostic package)
        loadstats.request_done(f"{request.method} {request.url.path}", (time.perf_counter() - t_req) * 1000)
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path.startswith(("/api/collections", "/api/computers", "/api/fields")):
        collections_.invalidate()  # recompute memberships immediately
    if request.url.path.startswith("/api/mail/view/"):
        # Mail preview in the iframe: inline styles only, no scripts, no loading of external content
        resp.headers["Content-Security-Policy"] = PREVIEW_CSP
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
    else:
        if "content-security-policy" not in resp.headers:  # Audit 2.29: keep a stricter policy set by the route (icons)
            resp.headers["Content-Security-Policy"] = CSP
        resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    # Audit 2026-11 (ZAP 90004/10063): no foreign page may embed our resources or keep a handle on our windows; the UI
    # needs no camera, microphone, location, payment or USB. COEP stays off (see .zap/rules.tsv)
    resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    resp.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    resp.headers["Permissions-Policy"] = PERMISSIONS_POLICY
    if request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    elif request.url.path.startswith("/static/") and "Cache-Control" not in resp.headers:
        # Have the browser revalidate the UI (app.js, i18n.js, CSS) on every load (ETag -> usually just "304 Not Modified"):
        # otherwise, after an update, the browser would show the old UI from its cache for days
        resp.headers["Cache-Control"] = "no-cache"
    if config.HTTPS:
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    return resp


def _from_request_parsing(exc):
    """True if the error arose directly in the endpoint (main.py) while converting input - not deeper in the program."""
    tb = exc.__traceback__
    last = None
    while tb:
        last = tb
        tb = tb.tb_next
    if not last:
        return False
    frame = last.tb_frame
    return frame.f_code.co_filename == __file__ and frame.f_code.co_name.startswith("api_")


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    """Unexpected errors: full message to the log and the container output, short message to the UI."""
    import traceback
    if isinstance(exc, (ValueError, TypeError, KeyError)) and _from_request_parsing(exc):
        # Unusable input (e.g. text instead of a number) - not an internal error
        return JSONResponse({"detail": f"Ungültige Eingabe: {str(exc)[:200]}"}, status_code=400)
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    print(f"Interner Fehler bei {request.method} {request.url.path}:\n{tb}", flush=True)
    try:
        pklog.error("system", f"Interner Fehler bei {request.method} {request.url.path}: {type(exc).__name__}: {exc}\n"
                              + tb[-3000:])
    except Exception:
        pass
    try:
        sess = auth.session_for(request.cookies.get(auth.COOKIE))
    except Exception:
        sess = None
    if request.url.path in ("/api/login", "/api/logout") or not sess or sess.get("role") != "admin" or sess.get("scope") is not None:
        # Details only for logged-in main admins - not for kiosk users, OU admins or an arbitrary cookie
        return JSONResponse({"detail": "Interner Fehler – Details im Protokoll"}, status_code=500)
    return JSONResponse({"detail": f"Interner Fehler ({type(exc).__name__}: {str(exc)[:300]}) – Details im Protokoll"},
                        status_code=500)


U = Depends(auth.current)
K = Depends(auth.current_kiosk)  # software kiosk: kiosk users and main admins
A = Depends(auth.any_session)    # session matters only (inactivity) - any valid session


def _err(e):
    raise HTTPException(400, str(e))


def _rerr(user, e):
    """Errors from repofiles/remote as an HTTP response: detail = {message, ...} (packages that use a path; duplicates)."""
    if isinstance(e, repofiles.RepoError):
        status = e.info.get("status") or e.status
        info = {k: v for k, v in e.info.items() if k != "status"}
        raise HTTPException(status, {"message": str(_repo_err(user, e)), **info} if info else str(_repo_err(user, e)))
    raise HTTPException(400, str(_repo_err(user, e)))


def _dmsg(user, e):
    """Error message when starting a deployment: on a break in the repository (2.26) OU admins get details
    only about files in their tenant folders, otherwise "derzeit nicht verfügbar" (currently unavailable)."""
    if isinstance(e, integrity.IntegrityError) and access.scoped(user):
        return integrity.public_message(e, _ou_prefixes(user))
    return e


def _ou_prefixes(user):
    """Repository folders of the tenants of an OU admin (lowercase, no trailing backslash) - None for main admins."""
    if not access.scoped(user):
        return None
    return [integrity.key(t.get("repo_folder") or "") for t in access.tenants(user) if (t.get("repo_folder") or "").strip()]


# --- Login -----------------------------------------------------------------
@app.post("/api/login")
def api_login(request: Request, response: Response, data: dict = Body(...)):
    ip = request.client.host if request.client else "?"
    token, info = auth.login(data.get("username"), data.get("password"), ip,
                             kiosk=bool(data.get("kiosk")) and kiosk.enabled())
    response.set_cookie(auth.COOKIE, token, httponly=True, secure=config.SECURE_COOKIE, samesite="strict",
                        max_age=config.SESSION_HOURS * 3600, path="/")
    return info


@app.post("/api/logout")
def api_logout(request: Request, response: Response):
    auth.logout(request.cookies.get(auth.COOKIE))
    response.delete_cookie(auth.COOKIE, path="/")
    return {"ok": True}


@app.get("/api/me")
def api_me(user=U):
    me = {"username": user["username"], "display_name": user["display_name"], "app": config.APP_NAME,
          "version": config.VERSION, "idle_minutes": auth.idle_minutes(), "scoped": access.scoped(user),
}
    if access.scoped(user):
        # OU admin: the UI hides everything that only main admins may do (the server blocks it anyway)
        me["tenants"] = [{"id": t["id"], "name": t["name"], "allow_packages": bool(t.get("allow_packages")),
                          "repo_folder": t.get("repo_folder") or ""} for t in access.tenants(user)]
        me["may_build"] = access.may_build(user)
        me["may_script"] = access.may_script(user)
        for t in me["tenants"]:
            t["allow_scripts"] = access.may_script(user, t["id"])
        me["computers"] = len(access.computer_ids(user))
    return me


@app.get("/api/news")
def api_news(user=U):
    """News in the app (sidebar "Neu"); for main admins additionally a newer version, if available."""
    return news.for_user(user)


@app.post("/api/news/seen")
def api_news_seen(data: dict = Body(default={}), user=U):
    return news.mark_seen(user, (data or {}).get("version"))


@app.get("/api/system/updates")
def api_updates(user=U):
    return news.settings()


@app.put("/api/system/updates")
def api_updates_save(data: dict = Body(...), user=U):
    try:
        out = news.save(data)
    except ValueError as e:
        _err(e)
    pklog.info("system", "Einstellungen „Neuigkeiten und Updates“ geändert.", user=user["username"])
    return out


@app.post("/api/system/updates/check")
def api_updates_check(user=U):
    """Ask GitHub for a new version now (otherwise once a day in the background)."""
    return {**news.check(force=True, who=user["username"]), "settings": news.settings()}


@app.post("/api/session/active")
def api_session_active(user=A):
    """The UI reports user input (at most once per minute)."""
    auth.touch(user["token_hash"])
    return {"remaining": int(auth.idle_remaining(user["token_hash"])), "idle_minutes": auth.idle_minutes()}


@app.get("/api/session/idle")
def api_session_idle(user=A):
    """Remaining time until logout due to inactivity - does not itself count as activity."""
    return {"remaining": int(auth.idle_remaining(user["token_hash"])), "idle_minutes": auth.idle_minutes()}


# --- Dashboard -----------------------------------------------------------------
@app.get("/api/dashboard")
def api_dashboard(user=U):
    d = _dashboard_scoped(user) if access.scoped(user) else _dashboard_all()
    d["layout"] = dashboard.view(user, lambda: _visible_collections(user))  # 2.69.0: own arrangement, collection tiles
    return d


@app.put("/api/dashboard/layout")
def api_dashboard_layout(data: dict = Body(...), user=U):
    """2.69.0: own arrangement of the overview (per user)."""
    try:
        return dashboard.save(user, data, _visible_collections(user))
    except ValueError as e:
        _err(e)


@app.delete("/api/dashboard/layout")
def api_dashboard_layout_reset(user=U):
    """2.69.0: back to the standard view."""
    dashboard.reset(user)
    return {"ok": True}


def _dashboard_all():
    v = db.val
    return {
        "computers": v("SELECT COUNT(*) FROM computers", default=0),
        "online": v("SELECT COUNT(*) FROM computers WHERE online=1", default=0),
        "scanned": v("SELECT COUNT(*) FROM computers WHERE scan_status='OK'", default=0),
        "scan_failed": v("SELECT COUNT(*) FROM computers WHERE scan_status='Fehler'", default=0),
        "never_scanned": v("SELECT COUNT(*) FROM computers WHERE last_scan IS NULL", default=0),
        "outdated_installs": v("SELECT COUNT(*) FROM software WHERE outdated=1", default=0),
        "outdated_computers": v("SELECT COUNT(DISTINCT computer_id) FROM software WHERE outdated=1", default=0),
        "pending_reboot": v("SELECT COUNT(*) FROM computers WHERE json_extract(extra,'$.pending_reboot')=1", default=0),
        "deploy_running": v("SELECT COUNT(*) FROM deployments WHERE status IN ('running','queued')", default=0),
        "deploy_failed_7d": v("SELECT COUNT(*) FROM deployment_targets t JOIN deployments d ON d.id=t.deployment_id "
                              "WHERE t.status='failed' AND d.created_at >= ?", (util.ago(days=7),), 0),
        "scanning": len(inventory.scanning_ids()),
        "packages_broken": v("SELECT COUNT(*) FROM packages WHERE json_extract(integrity, '$.state')='broken'", default=0),
        # 2.56.0: updates postponed for days because the program keeps being open (update lock)
        "inuse_long": v("SELECT COUNT(*) FROM inuse_postponed WHERE since <= ?", (util.ago(days=inuse.warn_days()),), 0),
        "os": db.q("SELECT COALESCE(os_name, ad_os, 'unbekannt') os, COUNT(*) n FROM computers GROUP BY 1 "
                   "ORDER BY n DESC LIMIT 8"),
        "top_outdated": db.q("SELECT name, winget_id, winget_latest, COUNT(DISTINCT computer_id) n FROM software "
                             "WHERE outdated=1 GROUP BY winget_id ORDER BY n DESC LIMIT 8"),
        "deployments": db.q("""SELECT d.id, d.name, d.status, d.created_at,
                               (SELECT COUNT(*) FROM deployment_targets t WHERE t.deployment_id=d.id) total,
                               (SELECT COUNT(*) FROM deployment_targets t WHERE t.deployment_id=d.id AND t.status='success') ok
                               FROM deployments d ORDER BY d.id DESC LIMIT 6"""),
        "logs": db.q("SELECT ts, level, category, message FROM logs WHERE level IN ('WARN','ERROR') "
                     "ORDER BY id DESC LIMIT 8"),
        "winget": winget.status(),
        "guard": guard.status(),
    }


def _dashboard_scoped(user):
    """Overview of an OU admin: the same key figures, but only over their computers."""
    w, p = access.sql_in(user, "c.id")
    ws, ps = access.sql_in(user, "computer_id")
    v = lambda sql, prm=(): db.val(sql, tuple(prm), 0)  # noqa: E731
    mine = access.computer_ids(user)
    deps = [d for d in db.q("""SELECT d.id, d.name, d.status, d.created_at FROM deployments d WHERE EXISTS (
                               SELECT 1 FROM deployment_targets t WHERE t.deployment_id=d.id AND t.computer_id IN
                               (SELECT value FROM json_each(?))) ORDER BY d.id DESC LIMIT 6""", (json.dumps(sorted(mine)),))]
    for d in deps:
        d["total"] = v(f"SELECT COUNT(*) FROM deployment_targets WHERE deployment_id=? AND {ws}", [d["id"]] + ps)
        d["ok"] = v(f"SELECT COUNT(*) FROM deployment_targets WHERE deployment_id=? AND status='success' AND {ws}", [d["id"]] + ps)
    return {
        "computers": v(f"SELECT COUNT(*) FROM computers c WHERE {w}", p),
        "online": v(f"SELECT COUNT(*) FROM computers c WHERE online=1 AND {w}", p),
        "scanned": v(f"SELECT COUNT(*) FROM computers c WHERE scan_status='OK' AND {w}", p),
        "scan_failed": v(f"SELECT COUNT(*) FROM computers c WHERE scan_status='Fehler' AND {w}", p),
        "never_scanned": v(f"SELECT COUNT(*) FROM computers c WHERE last_scan IS NULL AND {w}", p),
        "outdated_installs": v(f"SELECT COUNT(*) FROM software WHERE outdated=1 AND {ws}", ps),
        "outdated_computers": v(f"SELECT COUNT(DISTINCT computer_id) FROM software WHERE outdated=1 AND {ws}", ps),
        "pending_reboot": v(f"SELECT COUNT(*) FROM computers c WHERE json_extract(extra,'$.pending_reboot')=1 AND {w}", p),
        "deploy_running": v(f"""SELECT COUNT(DISTINCT t.deployment_id) FROM deployment_targets t JOIN deployments d
                                ON d.id=t.deployment_id WHERE d.status IN ('running','queued') AND {ws.replace('computer_id', 't.computer_id')}""", ps),
        "deploy_failed_7d": v(f"""SELECT COUNT(*) FROM deployment_targets t JOIN deployments d ON d.id=t.deployment_id
                                  WHERE t.status='failed' AND d.created_at >= ? AND {ws.replace('computer_id', 't.computer_id')}""",
                              [util.ago(days=7)] + ps),
        "scanning": len([i for i in inventory.scanning_ids() if i in mine]),
        "os": db.q(f"SELECT COALESCE(os_name, ad_os, 'unbekannt') os, COUNT(*) n FROM computers c WHERE {w} GROUP BY 1 "
                   "ORDER BY n DESC LIMIT 8", p),
        "top_outdated": db.q(f"SELECT name, winget_id, winget_latest, COUNT(DISTINCT computer_id) n FROM software "
                             f"WHERE outdated=1 AND {ws} GROUP BY winget_id ORDER BY n DESC LIMIT 8", ps),
        "deployments": deps,
        "logs": db.q(f"SELECT ts, level, category, message FROM logs WHERE level IN ('WARN','ERROR') AND {ws} "
                     "ORDER BY id DESC LIMIT 8", ps),
        "winget": winget.status(),
        "guard": None,
    }


# --- Computers --------------------------------------------------------------------
@app.get("/api/computers")
def api_computers(collection: int = 0, user=U):
    where, params = ("1=1", [])
    sw, sp = access.sql_in(user, "c.id")  # OU admin: only their computers
    if collection:
        try:
            where, params = collections_.where_for(collection)
        except ValueError as e:
            _err(e)
    rows = db.q(f"""SELECT c.id, c.name, c.dns_name, COALESCE(c.os_name, c.ad_os) os, c.os_display_version, c.os_build,
                    c.manufacturer, c.model, c.serial, c.current_user, c.ip_addresses, c.online, c.winrm, c.last_seen,
                    c.addr_problem, c.addr_detail, c.resolved_ip,
                    c.last_scan, c.scan_status, c.scan_error, c.ad_enabled, c.ad_present, c.dn, c.description,
                    c.last_boot, c.cpu, c.os_arch, c.mac_addresses, c.ad_last_logon, c.bios_version, c.created_at,
                    COALESCE(c.scan_allowed, 1) scan_allowed, json_extract(c.extra, '$.chassis_name') chassis,
                    json_extract(c.extra, '$.winget') winget, json_extract(c.extra, '$.user_states') user_states,
                    ROUND(c.ram_bytes/1073741824.0, 1) ram_gb,
                    (SELECT COUNT(*) FROM software s WHERE s.computer_id=c.id AND s.outdated=1) outdated
                    FROM computers c WHERE {where} AND {sw} ORDER BY c.name COLLATE NOCASE""", params + sp)
    scanning = set(inventory.scanning_ids())
    for r in rows:
        r["scanning"] = r["id"] in scanning
    return rows


LOGGEDON_PS = remote.LOGGEDON_PS


@app.post("/api/computers/{cid}/loggedon")
def api_computer_loggedon(cid: int, user=U):
    """Query logged-on users live (WinRM) and store them on the computer."""
    c = db.q1("SELECT * FROM computers WHERE id=?", (cid,))
    if not c:
        raise HTTPException(404)
    try:
        host = presence.direct_host(c)
    except ValueError as e:
        _err(e)
    if not remote.is_online(host)[1]:
        return {"ok": False, "user": c["current_user"], "live": False}
    try:
        out, _e, _ = remote.ps(host, LOGGEDON_PS)
    except remote.RemoteError as e:
        return {"ok": False, "user": c["current_user"], "live": False, "error": str(e)}
    # "PKUSERS:" without names = nobody logged on
    rest = out.split("PKUSERS:", 1)[1] if "PKUSERS:" in out else ""
    users = (rest.splitlines() or [""])[0].strip()
    states = remote.parse_states(out)  # 2.32.6: locked/disconnected
    db.ex("UPDATE computers SET current_user=?, extra=json_set(COALESCE(extra,'{}'), '$.user_states', json(?)) WHERE id=?",
          (users or None, json.dumps(states), cid))
    first = users.split(",")[0].strip() if users else ""
    if first:
        inventory._display_name(cid, first)
    elif c["current_user"]:
        db.ex("UPDATE computers SET extra=json_remove(COALESCE(extra,'{}'), '$.user_display_name') WHERE id=?", (cid,))
    extra = db.val("SELECT json_extract(extra, '$.user_display_name') FROM computers WHERE id=?", (cid,))
    return {"ok": True, "user": users, "display_name": extra if first else None, "live": True, "states": states}


@app.post("/api/computers")
def api_computer_add(data: dict = Body(...), user=U):
    name = (data.get("name") or "").strip()
    if not name or any(ch in name for ch in " \\/'\"`;"):
        _err("Ungültiger Computername.")
    if db.q1("SELECT id FROM computers WHERE lower(name)=lower(?) OR lower(dns_name)=lower(?)", (name, name)):
        _err("Computer existiert bereits.")
    short = name.split(".")[0]
    dns = name if "." in name else (f"{name}.{config.DOMAIN}" if config.DOMAIN else name)
    cid = db.ex("INSERT INTO computers(name, dns_name, ad_present, created_at) VALUES(?,?,0,?)",
                (short.upper(), dns, util.now()))
    pklog.info("system", f"Computer {name} manuell hinzugefügt.", user=user["username"], computer_id=cid)
    inventory.queue_scan(cid, user["username"])
    return {"id": cid}


def _member_collections(cid):
    out = []
    for col in db.q("SELECT id, name, type, builtin FROM collections WHERE type != 'folder' ORDER BY builtin DESC, sort, name"):
        try:
            w, p = collections_.where_for(col["id"])
            if db.val(f"SELECT 1 FROM computers c WHERE c.id = ? AND {w}", [cid] + p):
                out.append({"id": col["id"], "name": col["name"], "type": col["type"], "builtin": col["builtin"]})
        except Exception:
            continue
    return out


def _inv(cid, cat):
    raw = db.val("SELECT json FROM inventory_data WHERE computer_id=? AND category=?", (cid, cat))
    return json.loads(raw) if raw else []


@app.get("/api/computers/{cid}")
def api_computer(cid: int, user=U):
    c = db.q1("SELECT * FROM computers WHERE id=?", (cid,))
    if not c:
        raise HTTPException(404, "Computer nicht gefunden")
    c["extra"] = json.loads(c["extra"]) if c.get("extra") else {}
    c["scanning"] = inventory.is_scanning(cid)
    c["scan_user"] = config.service_login() if not access.scoped(user) else "Dienstkonto"  # Audit 2.29: name only for main admins
    sub = lambda sql: db.q(sql, (cid,))  # noqa: E731
    c["disks"] = sub("SELECT drive, label, fs, size, free FROM disks WHERE computer_id=? ORDER BY drive")
    c["network"] = sub("SELECT description, mac, ip, gateway, dns, dhcp FROM network WHERE computer_id=?")
    c["cpus"] = _inv(cid, "cpus")
    c["last_scan_info"] = db.q1("SELECT * FROM scan_history WHERE computer_id=? ORDER BY id DESC LIMIT 1", (cid,))
    # count per category for the sidebar
    counts = {r["category"]: r["n"] for r in db.q(
        "SELECT category, json_array_length(json) n FROM inventory_data WHERE computer_id=?", (cid,))}
    v = lambda sql: db.val(sql, (cid,), 0)  # noqa: E731
    counts.update({
        "software": v("SELECT COUNT(*) FROM software WHERE computer_id=?"),
        "software_outdated": v("SELECT COUNT(*) FROM software WHERE computer_id=? AND outdated=1"),
        "hotfixes": v("SELECT COUNT(*) FROM hotfixes WHERE computer_id=?"),
        "services": v("SELECT COUNT(*) FROM services WHERE computer_id=?"),
        "admins": v("SELECT COUNT(*) FROM local_admins WHERE computer_id=?"),
        "changes": v("SELECT COUNT(*) FROM software_changes WHERE computer_id=?"),
        "deployments": v("SELECT COUNT(*) FROM deployment_targets WHERE computer_id=?"),
        "scans": v("SELECT COUNT(*) FROM scan_history WHERE computer_id=?"),
        "disks": v("SELECT COUNT(*) FROM disks WHERE computer_id=?"),
        "device_problems": v("SELECT COUNT(*) FROM inventory_data d, json_each(d.json) j WHERE d.computer_id=? "
                             "AND d.category='devices' AND CAST(json_extract(j.value,'$.problem') AS INTEGER) > 0"),
    })
    c["counts"] = counts
    c["scan_profile"] = inventory._scanning.get(cid)
    from . import bereit
    c["staged"] = bereit.for_computer(cid)  # 2.68.19: updates that lie ready for the next start
    c["custom_scanners"] = [{"id": x["id"], "name": x["name"], "type": x["type"]}
                            for x in db.q("SELECT id, name, type FROM custom_scanners WHERE enabled=1 ORDER BY name")]
    return c


DEVICE_PROBLEMS = {1: "Nicht richtig konfiguriert", 3: "Treiber beschädigt", 10: "Gerät kann nicht starten",
                   12: "Keine freien Ressourcen", 18: "Treiber neu installieren", 22: "Deaktiviert",
                   24: "Gerät nicht vorhanden", 28: "Kein Treiber installiert", 31: "Funktioniert nicht richtig",
                   43: "Gerät hat Fehler gemeldet", 45: "Nicht angeschlossen", 52: "Treibersignatur ungültig"}


HIDDEN_DEVICE_CLASSES = {"VolumeSnapshot", "LegacyDriver", "SoftwareComponent"}


@app.get("/api/computers/{cid}/cat/{cat}")
def api_computer_category(cid: int, cat: str, user=U):
    sub = lambda sql: db.q(sql, (cid,))  # noqa: E731
    if cat == "software":
        return sub("""SELECT id, name, version, publisher, install_date, modified, arch, scope, product_code, uninstall_string,
                      quiet_uninstall, modify_path, install_location, size_kb, hive, reg_path, no_remove,
                      winget_id, winget_latest, outdated FROM software WHERE computer_id=? ORDER BY name COLLATE NOCASE""")
    if cat == "hotfixes":
        return sub("SELECT hotfix_id, description, installed_on, installed_by FROM hotfixes WHERE computer_id=? "
                   "ORDER BY installed_on DESC")
    if cat == "services":
        return sub("SELECT name, display_name, state, start_mode, account, description, path FROM services "
                   "WHERE computer_id=? ORDER BY display_name COLLATE NOCASE")
    if cat == "admins":
        return sub("SELECT name, type FROM local_admins WHERE computer_id=? ORDER BY name")
    if cat == "changes":
        return sub("SELECT ts, change, name, old_version, new_version FROM software_changes WHERE computer_id=? "
                   "ORDER BY id DESC LIMIT 1000")
    if cat == "deployments":
        return sub("""SELECT t.id, t.deployment_id, d.name, t.status, t.exit_code, t.message, t.started_at,
                      t.finished_at FROM deployment_targets t JOIN deployments d ON d.id=t.deployment_id
                      WHERE t.computer_id=? ORDER BY t.id DESC LIMIT 200""")
    if cat == "logs":
        return sub("SELECT ts, level, category, message, username FROM logs WHERE computer_id=? ORDER BY id DESC LIMIT 500")
    if cat == "scans":
        return {"history": sub("SELECT ts, status, duration_ms, user, error, warnings, profile_name FROM scan_history "
                               "WHERE computer_id=? ORDER BY id DESC"),
                "profiles": _computer_profiles(cid)}
    if cat == "collections":
        # 2.36.3 (Audit): OU admins do not see collections of other tenants here either (as in the collection list)
        vis = _visible_collections(user)
        return [c for c in _member_collections(cid) if vis is None or c["id"] in vis]
    if cat == "storage":
        return {"scans": diskusage.listing(cid)}
    if cat == "disks":
        return {"volumes": _inv(cid, "volumes") or sub("SELECT drive, label, fs, size, free FROM disks WHERE computer_id=?"),
                "physical": _inv(cid, "physical_disks")}
    if cat == "custom_fields":
        return db.q("""SELECT f.id, f.name, f.type, v.value FROM custom_fields f
                       LEFT JOIN custom_field_values v ON v.field_id=f.id AND v.computer_id=?
                       ORDER BY f.sort, f.name""", (cid,))
    if cat == "devices":
        rows = [r for r in _inv(cid, "devices") if r.get("class") not in HIDDEN_DEVICE_CLASSES]
        for r in rows:
            try:
                code = int(r.get("problem") or 0)
            except (TypeError, ValueError):
                code = 0
            r["problem_text"] = DEVICE_PROBLEMS.get(code, f"Code {code}") if code else ""
        return rows
    if cat in ("registry", "files", "wmi", "powershell"):
        out = []
        prof = db.q1("SELECT id, name FROM scan_profiles WHERE builtin_key=?", (cat,))
        for sc in db.q("SELECT id, name, target, extra FROM custom_scanners WHERE type=? AND enabled=1 ORDER BY name", (cat,)):
            upd = db.val("SELECT updated FROM inventory_data WHERE computer_id=? AND category=?", (cid, f"custom:{sc['id']}"))
            out.append({"id": sc["id"], "name": sc["name"], "target": sc["target"], "rows": _inv(cid, f"custom:{sc['id']}"),
                        "extra": json.loads(sc["extra"] or "{}"),
                        "updated": upd, "profile_id": prof["id"] if prof else None, "profile": prof["name"] if prof else None})
        return out
    if cat in inventory.CATEGORIES or cat in ("ad_groups", "office"):
        return _inv(cid, cat)
    _err("Unbekannte Kategorie")


@app.put("/api/computers/{cid}/fields")
def api_computer_fields(cid: int, data: dict = Body(...), user=U):
    with db.tx():
        for fid, val in (data.get("values") or {}).items():
            val = (str(val) if val is not None else "").strip()[:2000]
            if val:
                db.ex("INSERT INTO custom_field_values(computer_id, field_id, value) VALUES(?,?,?) "
                      "ON CONFLICT(computer_id, field_id) DO UPDATE SET value=excluded.value", (cid, int(fid), val))
            else:
                db.ex("DELETE FROM custom_field_values WHERE computer_id=? AND field_id=?", (cid, int(fid)))
    return {"ok": True}


# --- Actions on the client ------------------------------------------------------------
def _act(fn, *a):
    try:
        return fn(*a)
    except (ValueError, remote.RemoteError, ad.ADError) as e:
        _err(e)


@app.get("/api/software/{sid}/uninstall")
def api_uninstall_info(sid: int, user=U):
    sw = db.q1("SELECT s.*, c.name computer FROM software s JOIN computers c ON c.id=s.computer_id WHERE s.id=?", (sid,))
    if not sw:
        raise HTTPException(404)
    return {**uninstall.command_for(sw), "name": sw["name"], "version": sw["version"], "computer": sw["computer"],
            "uninstall_string": sw["uninstall_string"], "quiet_uninstall": sw["quiet_uninstall"],
            "scope": sw["scope"], "no_remove": sw.get("no_remove"), "hive": sw.get("hive"), "reg_path": sw.get("reg_path"),
            "pattern": re.sub(r"\s*\d+([.\-]\d+)+.*$", "", sw["name"] or "").strip() + "*"}


@app.get("/api/uninstall/overrides")
def api_uninstall_overrides(user=U):
    return db.q("SELECT * FROM uninstall_overrides ORDER BY pattern COLLATE NOCASE")


@app.delete("/api/uninstall/overrides/{oid}")
def api_uninstall_override_delete(oid: int, user=U):
    db.ex("DELETE FROM uninstall_overrides WHERE id=?", (oid,))
    return {"ok": True}


@app.post("/api/uninstall")
def api_uninstall(data: dict = Body(...), user=U):
    items = data.get("items") or []
    if access.scoped(user):
        for it in items:
            if not isinstance(it, dict) or not it.get("software_id"):
                raise HTTPException(403, "Nur Installationen auf Ihren Computern.")
            if it.get("remember"):
                # "Remember for all" applies to ALL computers - main admins only
                raise HTTPException(403, "Einen Deinstallationsbefehl für alle Computer merken dürfen nur Hauptadmins.")
            if (it.get("command") or "").strip() and not access.may_script(user):
                # Audit 2.29: a CHANGED command is custom code - like packages only with "custom packages allowed";
                # the detected command (prefilled) remains allowed
                sw = db.q1("SELECT * FROM software WHERE id=?", (int(it["software_id"]),)) or {}
                if it["command"].strip() != (uninstall.command_for(sw).get("command") or "").strip():
                    raise HTTPException(403, "Eigene Deinstallationsbefehle sind nur erlaubt, wenn für Ihren Mandanten „eigene Pakete“ "
                                             "und „Skript-Schritte“ freigegeben sind.")
            if it.get("run_as") == "deploy" or (it.get("command") and it.get("run_as") not in ("system", "user")):
                it["run_as"] = "system"  # OU admin: uninstall never as the service account (not even with an UninstallString)
            cid = db.val("SELECT computer_id FROM software WHERE id=?", (int(it["software_id"]),))
            if cid is None or not access.can_computer(user, cid):
                raise HTTPException(403, "Nur Installationen auf Ihren Computern.")
    if data.get("name") and data.get("computer_ids"):
        ids = access.check_ids(user, data["computer_ids"])
        ph = ",".join("?" * len(ids))
        items += [{"software_id": r["id"]} for r in db.q(
            f"SELECT id FROM software WHERE name=? AND computer_id IN ({ph})", [data["name"]] + ids)]
    deps = _act(uninstall.run, items, user["username"])
    pklog.info("deploy", f"Deinstallation gestartet ({len(items)} Installation(en)).", user=user["username"])
    return {"deployments": deps}


@app.post("/api/computers/{cid}/service")
def api_service(cid: int, data: dict = Body(...), user=U):
    res = _act(actions.service_action, cid, data.get("name"), data.get("action"), data.get("start_mode"))
    pklog.info("system", f"Dienst '{data.get('name')}': {data.get('action')} {data.get('start_mode') or ''} → {res.get('state')}",
               user=user["username"], computer_id=cid)
    return res


@app.post("/api/computers/{cid}/process/kill")
def api_kill(cid: int, data: dict = Body(...), user=U):
    _act(actions.kill_process, cid, data.get("pid"), data.get("name"))
    pklog.info("system", f"Prozess {data.get('name')} (PID {data.get('pid')}) beendet.", user=user["username"], computer_id=cid)
    return {"ok": True}


# --- Files on the client (via the administrative shares C$, D$ ...) ------------------
@app.get("/api/computers/{cid}/files")
def api_files_list(cid: int, path: str = "", user=U):
    try:
        if not path:
            dv = clientfiles.drives(cid)
            return {"drives": dv, "path": "", "items": []}
        return clientfiles.listing(cid, path)
    except clientfiles.FileError as e:
        _err(e)


@app.get("/api/computers/{cid}/files/search")
def api_files_search(cid: int, path: str = "", q: str = "", user=U):
    try:
        res = clientfiles.search(cid, path, q, user_key=user["username"].lower())
    except clientfiles.FileError as e:
        _err(e)
    pklog.info("file", f"Dateisuche „{q.strip()[:100]}“ in {res['path']}: {len(res['items'])} Treffer"
               + (" (über die Freigabe)" if res.get("via") == "smb" else ""), user=user["username"], computer_id=cid)
    return res


@app.post("/api/computers/{cid}/files/mkdir")
def api_files_mkdir(cid: int, data: dict = Body(...), user=U):
    try:
        clientfiles.mkdir(cid, data.get("path"), data.get("name"))
    except clientfiles.FileError as e:
        _err(e)
    pklog.info("file", f"Ordner angelegt: {data.get('path')}\\{data.get('name')}", user=user["username"], computer_id=cid)
    return {"ok": True}


@app.post("/api/computers/{cid}/files/rename")
def api_files_rename(cid: int, data: dict = Body(...), user=U):
    try:
        clientfiles.rename(cid, data.get("path"), data.get("name"), data.get("new"))
    except clientfiles.FileError as e:
        _err(e)
    pklog.info("file", f"Umbenannt: {data.get('name')} → {data.get('new')} in {data.get('path')}", user=user["username"], computer_id=cid)
    return {"ok": True}


@app.post("/api/computers/{cid}/files/delete")
def api_files_delete(cid: int, data: dict = Body(...), user=U):
    try:
        ok, errs = clientfiles.delete(cid, data.get("items"))
    except clientfiles.FileError as e:
        _err(e)
    pklog.warn("file", f"{ok} Eintrag/Einträge gelöscht auf Computer {cid}" + (f"; {len(errs)} Fehler" if errs else ""),
               user=user["username"], computer_id=cid)
    return {"ok": ok, "errors": errs}


@app.post("/api/computers/{cid}/files/transfer")
def api_files_transfer(cid: int, data: dict = Body(...), user=U):
    action = data.get("action") if data.get("action") in ("copy", "move") else None
    if not action:
        _err("Unbekannte Aktion.")
    try:
        ok, errs = clientfiles.transfer(cid, action, data.get("src"), data.get("items"), data.get("dst"))
    except clientfiles.FileError as e:
        _err(e)
    pklog.info("file", f"{ok} Eintrag/Einträge {'kopiert' if action == 'copy' else 'verschoben'} nach {data.get('dst')} "
               f"auf Computer {cid}", user=user["username"], computer_id=cid)
    return {"ok": ok, "errors": errs}


@app.get("/api/computers/{cid}/files/download")
def api_files_download(cid: int, path: str, name: str, check: int = 0, user=U):
    try:
        gen, size = clientfiles.open_read(cid, path, name)
    except clientfiles.FileError as e:
        _err(e)
    if check:
        # Pre-check by the UI: show errors as a message instead of switching to an error page
        gen.close()
        return {"ok": True, "size": size}
    pklog.info("file", f"Datei heruntergeladen: {path}\\{name}", user=user["username"], computer_id=cid)
    import urllib.parse
    fn = urllib.parse.quote(name)
    return StreamingResponse(gen, media_type="application/octet-stream",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fn}", "Content-Length": str(size)})


@app.post("/api/computers/{cid}/files/upload")
async def api_files_upload(cid: int, request: Request, path: str, name: str, user=U):
    import tempfile
    from starlette.concurrency import run_in_threadpool
    limit = 2 * 1024 ** 3
    fd, tmp = tempfile.mkstemp(prefix="pk-up-")
    size = 0
    try:
        with os.fdopen(fd, "wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    _err("Datei zu groß (höchstens 2 GB).")
                await run_in_threadpool(f.write, chunk)
        with open(tmp, "rb") as f:
            written = await run_in_threadpool(clientfiles.write_file, cid, path, name, f)
    except clientfiles.FileError as e:
        _err(e)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    pklog.info("file", f"Datei hochgeladen: {path}\\{name} ({written} Bytes)", user=user["username"], computer_id=cid)
    return {"ok": True, "size": written}


@app.get("/api/computers/{cid}/eventlog")
def api_eventlog(cid: int, log: str = "System", level: int = 0, count: int = 100, q: str = "", user=U):
    if not db.q1("SELECT id FROM computers WHERE id=?", (cid,)):
        raise HTTPException(404)
    res = _act(actions.event_log, cid, log, level, count, q)
    res["logs"] = [{"key": k, "label": v} for k, v in actions.EVENT_LOGS.items()]
    return res


@app.get("/api/computers/{cid}/gphistory")
def api_gphistory(cid: int, hours: int = 24, user=U):
    """2.47.0: Group Policy processing runs of the computer (live via WinRM)."""
    if not db.q1("SELECT id FROM computers WHERE id=?", (cid,)):
        raise HTTPException(404)
    return _act(gphistory.history, cid, hours)


@app.get("/api/computers/{cid}/gpresult")
def api_gpresult(cid: int, scope: str = "computer", account: str = "", user=U):
    """2.48.0: Resultant Set of Policy (gpresult /x) of the computer or of a user on it - on request only."""
    if not db.q1("SELECT id FROM computers WHERE id=?", (cid,)):
        raise HTTPException(404)
    return _act(gphistory.rsop, cid, scope, account or None)


@app.post("/api/computers/{cid}/live/{what}")
def api_live(cid: int, what: str, user=U):
    fn = {"processes": actions.live_processes, "services": actions.live_services}.get(what)
    if not fn:
        _err("Unbekannt")
    return {"count": _act(fn, cid)}


@app.post("/api/computers/{cid}/secrets/{what}")
def api_secrets(cid: int, what: str, user=U):
    c = db.q1("SELECT id, name, dn FROM computers WHERE id=?", (cid,))
    if not c:
        raise HTTPException(404)
    if what == "laps":
        res = _act(ad.laps, c["dn"], c["name"])
        label = "LAPS-Kennwort"
    elif what == "bitlocker":
        res = _act(ad.bitlocker_keys, c["dn"], c["name"])
        label = "BitLocker-Schlüssel (AD)"
    elif what == "bitlocker_client":
        res = {"keys": _act(actions.bitlocker_from_client, cid)}
        label = "BitLocker-Schlüssel (vom Client)"
    else:
        _err("Unbekannt")
    pklog.warn("secret", f"{label} von {c['name']} angezeigt.", user=user["username"], computer_id=cid)
    return res


# --- Tools ---------------------------------------------------
TOOL_FIELDS = ["name", "folder", "type", "script", "run_as", "confirm", "description", "hotkey", "repo_path", "scan_after",
               "scan_profile_id", "timeout_s", "success_codes"]


@app.get("/api/tools")
def api_tools(user=U):
    rows = db.q("SELECT * FROM tools ORDER BY folder COLLATE NOCASE, sort, name COLLATE NOCASE")
    if user.get("scope") is not None:
        # Audit 2026-11: OU admins may RUN the tools of the main admins, but not read their code (could contain secrets)
        rows = [{**r, "script": "", "repo_path": ""} for r in rows]
    return {"tools": rows,
            "types": tools.TYPES, "run_as": tools.RUN_AS, "builtin_hotkeys": tools.builtin_hotkeys(),
            "scan_after": tools.SCAN_AFTER, "default_timeout": tools.DEFAULT_TIMEOUT,
            "profiles": [{"id": p["id"], "name": p["name"], "is_default": bool(p.get("is_default"))} for p in profiles.all_profiles()]}


@app.put("/api/tools-hotkeys")
def api_tools_hotkeys(data: dict = Body(default={}), user=U):
    """2.32.4: keyboard shortcuts of the built-in tools (the same for everyone)."""
    try:
        out = tools.save_builtin_hotkeys((data or {}).get("builtin") or {})
    except ValueError as e:
        _err(e)
    pklog.info("tool", "Tastenkürzel der eingebauten Tools geändert.", user=user["username"])
    return {"builtin_hotkeys": out}


def _tool_values(data, tid=None):
    d = {k: data.get(k) for k in TOOL_FIELDS}
    d["name"] = (d["name"] or "").strip()
    d["folder"] = (d["folder"] or "").strip().upper()[:60]
    d["run_as"] = d.get("run_as") or "service"
    d["confirm"] = 1 if d.get("confirm") else 0
    try:
        tools.validate(d)
        d["hotkey"] = tools.norm_hotkey(d.get("hotkey")) or None
        tools.check_hotkey(d["hotkey"], f"tool:{tid}" if tid else None)
    except ValueError as e:
        _err(e)
    return d


@app.post("/api/tools")
def api_tool_create(data: dict = Body(...), user=U):
    d = _tool_values(data)
    tid = db.ex(f"INSERT INTO tools({', '.join(TOOL_FIELDS)}, created_at) VALUES({', '.join('?' * len(TOOL_FIELDS))}, ?)",
                tuple(d[k] for k in TOOL_FIELDS) + (util.now(),))
    pklog.info("tool", f"Tool '{d['name']}' angelegt.", user=user["username"])
    return {"id": tid}


@app.put("/api/tools/{tid}")
def api_tool_update(tid: int, data: dict = Body(...), user=U):
    d = _tool_values(data, tid)
    db.ex(f"UPDATE tools SET {', '.join(k + '=?' for k in TOOL_FIELDS)} WHERE id=?", tuple(d[k] for k in TOOL_FIELDS) + (tid,))
    pklog.info("tool", f"Tool '{d['name']}' geändert.", user=user["username"])
    return {"ok": True}


@app.delete("/api/tools/{tid}")
def api_tool_delete(tid: int, user=U):
    db.ex("DELETE FROM tools WHERE id=?", (tid,))
    return {"ok": True}


@app.post("/api/tools/{tid}/run")
def api_tool_run(tid: int, data: dict = Body(...), user=U):
    t = db.q1("SELECT * FROM tools WHERE id=?", (tid,))
    if not t:
        raise HTTPException(404)
    cid = access.need_computer(user, data.get("computer_id"))
    name = db.val("SELECT name FROM computers WHERE id=?", (cid,), "?")
    if t["type"] == "url":
        c = db.q1("SELECT * FROM computers WHERE id=?", (cid,))
        if not c:
            raise HTTPException(404, "Computer nicht gefunden")
        try:
            return {"url": tools.substitute(t["script"], c, mode="url")}
        except ValueError as e:
            _err(e)
    res = _act(tools.run, t, cid)
    pklog.info("tool", f"Tool '{t['name']}' auf {name} ausgeführt (Exitcode {res['exit']}, {res['seconds']} s).",
               user=user["username"], computer_id=cid)
    tools.scan_after(t, cid, user["username"], res.get("ok", not res["exit"]), res)  # 2.32.7: as in the job
    return res


# --- Disk space analysis ------------------------------------------------------------------
@app.get("/api/computers/{cid}/diskusage")
def api_du_list(cid: int, user=U):
    drives = db.q("SELECT drive, size, free FROM disks WHERE computer_id=? ORDER BY drive", (cid,))
    return {"scans": diskusage.listing(cid), "drives": drives}


@app.post("/api/computers/{cid}/diskusage")
def api_du_start(cid: int, data: dict = Body(default={}), user=U):
    try:
        jid = diskusage.start(cid, data.get("path") or "C:\\", data.get("depth") or 4, user["username"])
    except ValueError as e:
        _err(e)
    return {"job": jid}


@app.get("/api/diskusage/jobs/{jid}")
def api_du_job(jid: str, user=U):
    j = diskusage.job(jid)
    if not j:
        raise HTTPException(404, "Auftrag nicht gefunden (Server neu gestartet?)")
    return j


@app.get("/api/diskusage/{sid}")
def api_du_get(sid: int, user=U):
    r = diskusage.get(sid)
    if not r:
        raise HTTPException(404, "Analyse nicht gefunden")
    return r


@app.delete("/api/diskusage/{sid}")
def api_du_delete(sid: int, user=U):
    db.ex("DELETE FROM disk_usage WHERE id=?", (sid,))
    return {"ok": True}


@app.post("/api/tools/builtin/{what}")
def api_tool_builtin(what: str, data: dict = Body(...), user=U):
    cid = access.need_computer(user, data.get("computer_id"))
    c = db.q1("SELECT * FROM computers WHERE id=?", (cid,))
    if not c:
        raise HTTPException(404)
    if what == "ping":
        return tools.ping(c)
    if what == "wake":
        res = tools.wake(c)
        via = ", ".join(res.get("relay") or []) or "nur Container"
        pklog.info("tool", f"Wake-on-LAN an {c['name']} gesendet (über {via}).", user=user["username"], computer_id=cid)
        if res.get("exit") == 0:
            res["watch"] = tools.watch_wake(c, res.get("relay") or [], user["username"])  # 2.31: wait for the wake-up
        return res
    _err("Unbekanntes Tool")


@app.get("/api/computers/{cid}/wake")
def api_wake_state(cid: int, user=U):
    """2.31: Has the computer woken up after Wake-on-LAN? (waiting / woke up after ... s / did not wake up)"""
    return tools.wake_state(cid) or {"state": "none"}


@app.post("/api/tools/{tid}/jobs")
def api_tool_job(tid: int, data: dict = Body(...), user=U):
    t = db.q1("SELECT * FROM tools WHERE id=?", (tid,))
    if not t:
        raise HTTPException(404)
    if t["type"] == "url":
        _err("URL-Tools werden im Browser geöffnet.")
    ids = access.check_ids(user, data.get("ids"))[:500]
    if not ids:
        _err("Keine Computer ausgewählt.")
    return {"job": tools.start_job(t, ids, user["username"])}


@app.post("/api/tools-command")
def api_tool_command(data: dict = Body(...), user=U):
    """2.34: Run a command (PowerShell/CMD) directly on the selected computers - without creating a tool. Like creating
    tools only for main admins (OU admins: route not enabled)."""
    if access.scoped(user):
        raise HTTPException(403, "Nur für Hauptadmins.")
    try:
        t = tools.adhoc_tool(data or {})
    except ValueError as e:
        _err(e)
    ids = access.check_ids(user, data.get("ids"))[:500]
    if not ids:
        _err("Keine Computer ausgewählt.")
    # Deliberately keep the command text out of the log (may contain a password) - only type, scope and targets
    n = len(t["script"].splitlines())
    pklog.info("tool", f"{t['name']} auf {len(ids)} Computer(n) gestartet ({n} Zeile(n), Text nicht protokolliert).",
               user=user["username"])
    return {"job": tools.start_job(t, ids, user["username"]), "name": t["name"]}


@app.get("/api/tooljobs/{jid}")
def api_tool_job_status(jid: str, user=U):
    j = tools.job(jid)
    if not j:
        raise HTTPException(404, "Job nicht (mehr) vorhanden")
    return j


@app.post("/api/computers/heartbeat")
def api_heartbeat_now(data: dict = Body(...), user=U):
    """Check immediately whether the selected computers are reachable."""
    from concurrent.futures import ThreadPoolExecutor
    ids = access.check_ids(user, data.get("ids"))[:1000]
    comps = [db.q1(f"SELECT {presence.COLUMNS} FROM computers WHERE id=?", (i,)) for i in ids]
    comps = [c for c in comps if c]
    with ThreadPoolExecutor(max_workers=32) as ex:
        # Manual: resolve the address afresh and re-check the identity immediately (do not wait for the cache)
        res = list(ex.map(lambda c: (c, presence.probe(c, force=True)), comps))
    now = util.now()
    came = [c["id"] for c, (online, winrm) in res if presence.update(c["id"], online, winrm, None, now)]
    reachable = [c["id"] for c, (online, winrm) in res if winrm]
    import threading
    # One after another in a background thread: first "just became reachable", then "not yet served"
    threading.Thread(target=lambda: (presence.notify(came), presence.after_heartbeat(reachable)),
                     name="presence", daemon=True).start()
    return {"online": sum(1 for _c, (o, _w) in res if o), "offline": sum(1 for _c, (o, _w) in res if not o)}


@app.post("/api/computers/scan_allowed")
def api_scan_allowed(data: dict = Body(...), user=U):
    ids = [int(i) for i in data.get("ids") or []]
    allowed = 1 if data.get("allowed") else 0
    with db.tx():
        for i in ids:
            db.ex("UPDATE computers SET scan_allowed=? WHERE id=?", (allowed, i))
    pklog.info("scan", f"Automatisches Scannen für {len(ids)} Computer {'erlaubt' if allowed else 'gesperrt'}.",
               user=user["username"])
    return {"ok": True}


# --- Custom scanners and user-defined fields ------------------------------------
@app.get("/api/scanners")
def api_scanners(user=U):
    return scanners.list_all()


def _scanner_values(data):
    d = {"name": (data.get("name") or "").strip(), "type": data.get("type"), "target": (data.get("target") or "").strip(),
         "extra": json.dumps({"recurse": bool(data.get("recurse")), "namespace": (data.get("namespace") or "").strip(),
                              "bytes_mode": data.get("bytes_mode") if data.get("bytes_mode") in ("auto", "list", "off") else "auto",
                              "bytes_cols": ", ".join(x.strip() for x in str(data.get("bytes_cols") or "").split(",") if x.strip())[:500]}),
         "enabled": 1 if data.get("enabled", True) else 0}
    try:
        scanners.validate(d)
    except ValueError as e:
        _err(e)
    return d


@app.post("/api/scanners")
def api_scanner_create(data: dict = Body(...), user=U):
    d = _scanner_values(data)
    sid = db.ex("INSERT INTO custom_scanners(name, type, target, extra, enabled, created_at) VALUES(?,?,?,?,?,?)",
                (d["name"], d["type"], d["target"], d["extra"], d["enabled"], util.now()))
    profiles.add_scanner(sid, [int(i) for i in data.get("profiles") or []])
    pklog.info("system", f"Eigener Scanner '{d['name']}' angelegt.", user=user["username"])
    return {"id": sid}


@app.put("/api/scanners/{sid}")
def api_scanner_update(sid: int, data: dict = Body(...), user=U):
    d = _scanner_values(data)
    collections_.invalidate_scanner(sid)  # re-determine size columns (bytes_mode)
    old = db.q1("SELECT type, target, extra FROM custom_scanners WHERE id=?", (sid,))
    if not old:
        raise HTTPException(404, "Scanner nicht gefunden")
    db.ex("UPDATE custom_scanners SET name=?, type=?, target=?, extra=?, enabled=? WHERE id=?",
          (d["name"], d["type"], d["target"], d["extra"], d["enabled"], sid))
    if health.scanner_changed(old, d):  # 2.57.0: scanner health compares the results before/after this change
        db.ex("UPDATE custom_scanners SET updated_at=? WHERE id=?", (util.now(), sid))
    health.invalidate()
    if "profiles" in data:
        profiles.add_scanner(sid, [int(i) for i in data.get("profiles") or []])
    return {"ok": True}


@app.post("/api/scanners/test")
def api_scanner_test(data: dict = Body(...), user=U):
    """Run a custom scanner immediately on a computer and show the result (for saved scanners
    it is also stored on the computer)."""
    d = _scanner_values(data)
    c = db.q1("SELECT * FROM computers WHERE id=?", (int(data.get("computer_id") or 0),))
    if not c:
        _err("Bitte einen Computer wählen.")
    sid = int(data.get("id") or 0)
    sc = {**d, "id": sid or 0}
    script = "\n".join([inventory.PRELUDE, scanners.script_for([sc]), inventory.SCAN_END])
    t0 = time.time()
    try:
        out, err, _ = remote.ps(presence.direct_host(c), script)
    except (ValueError, remote.RemoteError) as e:
        _err(e)
    idx = out.find("PKJSON:")
    if idx < 0:
        _err("Keine Daten erhalten. " + (err or "")[:500])
    res = json.loads(util.first_line(out[idx + 7:], "{}"))
    rows = (res.get("custom") or {}).get(str(sc["id"])) or []
    rows = rows if isinstance(rows, list) else [rows]
    if sid and db.val("SELECT 1 FROM custom_scanners WHERE id=?", (sid,)):
        inventory._inv(c["id"], f"custom:{sid}", rows, util.now())
    pklog.info("scan", f"Scanner '{d['name']}' auf {c['name']} getestet ({len(rows)} Zeilen).", user=user["username"],
               computer_id=c["id"])
    return {"rows": rows, "ms": int((time.time() - t0) * 1000), "computer": c["name"], "saved": bool(sid)}


@app.delete("/api/scanners/{sid}")
def api_scanner_delete(sid: int, user=U):
    used = collections_.scanner_refs(sid)  # 2.57.0: otherwise the collection would lose its condition
    if used:
        _err("Wird noch verwendet und kann deshalb nicht gelöscht werden: " + ", ".join(used[:6])
             + (f" und {len(used) - 6} weitere" if len(used) > 6 else "") + ". Bitte dort zuerst entfernen.")
    db.ex("DELETE FROM custom_scanners WHERE id=?", (sid,))
    health.invalidate()
    db.ex("DELETE FROM inventory_data WHERE category=?", (f"custom:{sid}",))
    profiles.remove_scanner(sid)
    return {"ok": True}


# --- Scan profiles ------------------------------------------------------------------------
def _computer_profiles(cid):
    out = []
    ps = {r["profile_id"]: r for r in db.q("SELECT * FROM profile_scans WHERE computer_id=?", (cid,))}
    for p in profiles.all_profiles():
        r = ps.get(p["id"]) or {}
        member = cid in profiles.members(p) if profiles.has_targets(p) else False
        if not member and not r:
            continue
        out.append({"id": p["id"], "name": p["name"], "is_default": p["is_default"], "member": member,
                    "last_scan": r.get("last_scan"), "last_attempt": r.get("last_attempt"),
                    "status": r.get("status"), "pending": r.get("pending")})
    return out


def _visible_collections(user, rows=None, counts=None):
    """2.29.9: Which collections an OU admin sees - only those of their scope, not the whole domain:
    - the collections of their tenants including subfolders,
    - any other collection only if it contains at least one of their computers (e.g. an exception group),
    - the default collections ("Online", "Veraltete Software" ... - they only show their computers anyway),
    - plus the parent folders so that the tree stays readable.
    The collections of other tenants always stay hidden. None = all (main admin)."""
    mine = access.computer_ids(user)
    if mine is None:
        return None
    rows = rows if rows is not None else db.q("SELECT id, parent_id, type, builtin, tenant_id FROM collections")
    kids, par = {}, {}
    for r in rows:
        kids.setdefault(r["parent_id"], []).append(r["id"])
        par[r["id"]] = r["parent_id"]

    def tree(ids):
        out, todo = set(), list(ids)
        while todo:
            x = todo.pop()
            if x in out:
                continue
            out.add(x)
            todo.extend(kids.get(x, []))
        return out
    own_ids = {c for t in access.tenants(user) for c in access.tenant_cols(t)}
    # 2.30: collections created by OU admins - those of their own tenant are included, foreign ones stay hidden
    tids = access.tenant_ids(user)
    own_ids |= {r["id"] for r in rows if r.get("tenant_id") and r["tenant_id"] in tids}
    other = {r["id"] for r in rows if r.get("tenant_id") and r["tenant_id"] not in tids}
    own = tree(own_ids)
    foreign = tree(({c for t in db.q("SELECT collection_id, collection_ids FROM tenants") for c in access.tenant_cols(t)}
                    | other) - own_ids) - own
    keep = set(own)
    for r in rows:
        if r["id"] in foreign or r["type"] == "folder":
            continue
        if r["builtin"] == 1:
            keep.add(r["id"])
            continue
        n = (counts or {}).get(r["id"])
        if n is None:
            try:
                n = len(set(collections_.member_ids(r["id"])) & mine)
            except Exception:
                n = 0
        if n:
            keep.add(r["id"])
    for x in list(keep):  # parent folders/collections for the tree
        p, n = par.get(x), 0
        while p and p not in foreign and n < 50:
            keep.add(p)
            p, n = par.get(p), n + 1
    return keep


def _collection_choices(user=None):
    """Collections for selection (without folders) with the path of the parent folders/collections - for a structured,
    alphabetical selection list (schedules, scan profiles, kiosk, conditions)."""
    rows = db.q("SELECT id, name, parent_id, type, builtin, ad_kind FROM collections")
    by_id = {r["id"]: r for r in rows}

    def parts(r):
        out, seen, p = [], set(), r["parent_id"]
        while p and p in by_id and p not in seen and len(out) < 20:
            seen.add(p)
            out.append([by_id[p]["name"], by_id[p]["builtin"] or 0])
            p = by_id[p]["parent_id"]
        return list(reversed(out))
    items = []
    for r in rows:
        if r["type"] == "folder":
            continue
        pp = parts(r)
        # path: for sorting/display; pparts: [name, builtin] per level - the UI translates built-in names
        items.append({"id": r["id"], "name": r["name"], "path": " › ".join(x[0] for x in pp), "pparts": pp,
                      "builtin": r["builtin"] or 0, "ad": bool(r["ad_kind"])})
    items.sort(key=lambda x: (x["path"].lower(), x["name"].lower()))
    vis = _visible_collections(user) if user is not None else None
    if vis is not None:
        items = [x for x in items if x["id"] in vis]
    all_name = "Alle Computer (gesamter Bestand)" if vis is None else "Alle Computer Ihres Bereichs"
    return [{"id": profiles.ALL_COMPUTERS, "name": all_name, "path": "", "builtin": 1, "ad": False}] + items


@app.get("/api/scanprofiles")
def api_profiles(user=U):
    out = []
    mine = access.computer_ids(user)
    vis = _visible_collections(user) if mine is not None else None
    for p in profiles.all_profiles():
        p.update(profiles.summary(p, only=mine))
        if mine is not None:
            # 2.36.3 (Audit): OU admins see neither foreign computer IDs nor collections of other tenants; the numbers
            # apply only to their scope (as on the dashboard)
            p["computers"] = [c for c in p.get("computers") or [] if int(c) in mine]
            p["collections"] = [c for c in p.get("collections") or [] if c == profiles.ALL_COMPUTERS or c in vis]
        out.append(p)
    return {"profiles": out, "modules": inventory.module_list(), "scanners": scanners.list_all(),
            "collections": _collection_choices(user), "trigger_types": profiles.TRIGGER_TYPES}


@app.get("/api/scanprofiles/{pid}")
def api_profile(pid: int, user=U):
    p = profiles.get(pid)
    if not p:
        raise HTTPException(404, "Scanprofil nicht gefunden")
    p.update(profiles.summary(p))
    rows = db.q("""SELECT c.id, c.name, c.online, ps.last_scan, ps.last_attempt, ps.status, ps.pending
                   FROM computers c LEFT JOIN profile_scans ps ON ps.computer_id=c.id AND ps.profile_id=?
                   ORDER BY c.name""", (pid,))
    mem = profiles.members(p) if profiles.has_targets(p) else set()
    p["members"] = [r for r in rows if r["id"] in mem]
    return p


@app.post("/api/scanprofiles")
def api_profile_create(data: dict = Body(...), user=U):
    try:
        pid = profiles.save(None, data)
    except ValueError as e:
        _err(e)
    pklog.info("system", f"Scanprofil '{data.get('name')}' angelegt.", user=user["username"])
    return {"id": pid}


@app.put("/api/scanprofiles/{pid}")
def api_profile_update(pid: int, data: dict = Body(...), user=U):
    if not profiles.get(pid):
        raise HTTPException(404)
    try:
        profiles.save(pid, data)
    except ValueError as e:
        _err(e)
    pklog.info("system", f"Scanprofil '{data.get('name')}' geändert.", user=user["username"])
    return {"ok": True}


@app.post("/api/scanprofiles/{pid}/duplicate")
def api_profile_dup(pid: int, user=U):
    p = profiles.get(pid)
    if not p:
        raise HTTPException(404)
    p["name"] = p["name"] + " (Kopie)"
    for t in p["triggers"]:
        t.pop("id", None)
    return {"id": profiles.save(None, p)}


@app.post("/api/scanprofiles/{pid}/default")
def api_profile_default(pid: int, user=U):
    if not profiles.get(pid):
        raise HTTPException(404)
    profiles.set_default(pid)
    return {"ok": True}


@app.delete("/api/scanprofiles/{pid}")
def api_profile_delete(pid: int, user=U):
    try:
        profiles.delete(pid)
    except ValueError as e:
        _err(e)
    pklog.info("system", f"Scanprofil #{pid} gelöscht.", user=user["username"])
    return {"ok": True}


@app.post("/api/scanprofiles/{pid}/scan")
def api_profile_scan(pid: int, data: dict = Body(...), user=U):
    """Run a profile immediately: on the given computers or all online members of the collections."""
    p = profiles.get(pid)
    if not p:
        raise HTTPException(404)
    ids = [int(i) for i in data.get("ids") or []]
    if not ids:
        mem = profiles.members(p)
        ids = [r["id"] for r in db.q("SELECT id FROM computers WHERE online=1 AND winrm=1") if r["id"] in mem]
    n = sum(1 for i in ids if inventory.queue_scan(i, user["username"], pid))
    return {"queued": n, "busy": len(ids) - n}


@app.get("/api/fields")
def api_fields(user=U):
    return db.q("""SELECT f.*, (SELECT COUNT(*) FROM custom_field_values v WHERE v.field_id=f.id) used
                   FROM custom_fields f ORDER BY sort, name""")


@app.post("/api/fields")
def api_field_create(data: dict = Body(...), user=U):
    name = (data.get("name") or "").strip()
    if not name:
        _err("Name fehlt")
    typ = data.get("type") if data.get("type") in ("text", "number", "date", "bool") else "text"
    return {"id": db.ex("INSERT INTO custom_fields(name, type) VALUES(?,?)", (name[:100], typ))}


@app.delete("/api/fields/{fid}")
def api_field_delete(fid: int, user=U):
    key = f'"cf_{int(fid)}"'
    used = [f"Sammlung „{r['name']}“" for r in db.q("SELECT name, filters FROM collections") if key in (r["filters"] or "")]
    used += [f"Eigener Bericht „{r['name']}“" for r in db.q("SELECT name, definition FROM custom_reports") if key in (r["definition"] or "")]
    if used:
        _err("Das Feld wird noch verwendet: " + ", ".join(used[:6]) + ". Bitte dort zuerst entfernen.")
    db.ex("DELETE FROM custom_fields WHERE id=?", (fid,))
    return {"ok": True}


@app.put("/api/computers/{cid}")
def api_computer_update(cid: int, data: dict = Body(...), user=U):
    db.ex("UPDATE computers SET notes=? WHERE id=?", ((data.get("notes") or "")[:4000], cid))
    return {"ok": True}


@app.delete("/api/computers/{cid}")
def api_computer_delete(cid: int, user=U):
    name = db.val("SELECT name FROM computers WHERE id=?", (cid,))
    db.ex("DELETE FROM computers WHERE id=?", (cid,))
    pklog.info("system", f"Computer {name} gelöscht.", user=user["username"])
    return {"ok": True}


@app.post("/api/computers/scan")
def api_scan(data: dict = Body(...), user=U):
    ids = access.check_ids(user, data.get("ids"))
    pid = int(data["profile_id"]) if data.get("profile_id") else None
    if pid and not profiles.get(pid):
        _err("Scanprofil nicht gefunden.")
    n = sum(1 for i in ids if inventory.queue_scan(i, user["username"], pid))
    return {"queued": n, "busy": len(ids) - n}


@app.post("/api/computers/{cid}/test")
def api_test(cid: int, user=U):
    c = db.q1("SELECT id, name, dns_name, addr_problem, addr_detail FROM computers WHERE id=?", (cid,))
    if not c:
        raise HTTPException(404)
    try:
        host = presence.direct_host(c)  # 2.38.10 (Audit): log in/write to ADMIN$ only under a confirmed address
    except ValueError as e:
        _err(e)
    return remote.test_connection(host)


def server_role(c):
    """2.34: "dc" (domain controller), "server" or None - from the scan (ProductType 2/3), otherwise from the operating system."""
    try:
        ex = json.loads(c.get("extra") or "{}")
    except ValueError:
        ex = {}
    pt = ex.get("product_type")
    try:
        pt = int(pt) if pt not in (None, "") else None
    except (TypeError, ValueError):
        pt = None
    if pt == 2:
        return "dc"
    if pt == 3 or (pt is None and "server" in str(c.get("os_name") or c.get("ad_os") or "").lower()):
        return "server"
    return None


@app.post("/api/computers/power-check")
def api_power_check(data: dict = Body(...), user=U):
    """2.34: Before restart/shutdown - which targets are servers or domain controllers, how many users are logged on?"""
    ids = access.check_ids(user, data.get("ids"))
    out, rows = [], []
    for k in range(0, len(ids), 500):  # all targets (the action has no limit either), in blocks for SQLite
        part = ids[k:k + 500]
        rows += db.q(f"SELECT id, name, os_name, ad_os, extra, current_user FROM computers WHERE id IN ({','.join('?' * len(part))}) "
                     "ORDER BY name COLLATE NOCASE", part)
    for c in rows:
        role = server_role(c)
        if role:
            users = [u for u in str(c.get("current_user") or "").split(",") if u.strip()]
            out.append({"id": c["id"], "name": c["name"], "role": role, "users": len(users)})
    return {"servers": out}


@app.post("/api/computers/{cid}/action")
def api_action(cid: int, data: dict = Body(...), user=U):
    c = db.q1("SELECT id, name, dns_name, addr_problem, addr_detail FROM computers WHERE id=?", (cid,))
    if not c:
        raise HTTPException(404)
    act = data.get("action")
    from . import gpupdate, rebootmsg
    # 2.32.3: selectable delay (0 = immediately ... 24 h, default 60 s). /t > 0 closes programs forcibly anyway (/f);
    # with 0 explicitly /f, otherwise a program with unsaved data holds up the restart
    try:
        secs = int(data.get("seconds", 60))
    except (TypeError, ValueError):
        _err("Ungültige Wartezeit")
    if not 0 <= secs <= rebootmsg.MAX_DELAY:
        _err("Die Wartezeit muss zwischen 0 Sekunden und 24 Stunden liegen.")
    force = " /f" if secs == 0 else ""
    cmds = {"restart": f"& shutdown.exe /r /t {secs}{force} /c " + util.psq(rebootmsg.text_delay("restart", secs)),
            "shutdown": f"& shutdown.exe /s /t {secs}{force} /c " + util.psq(rebootmsg.text_delay("shutdown", secs)),
            "abort": "shutdown.exe /a",
            # 2.38.4: computer policy directly, user policy in the session of each logged-on user - over WinRM
            # alone, "user policy refreshed" only applied to the service account (see gpupdate.py)
            "gpupdate": gpupdate.script()}
    if act not in cmds:
        _err("Unbekannte Aktion")
    try:
        out, err, _ = remote.ps(presence.direct_host(c), cmds[act])
    except (ValueError, remote.RemoteError) as e:
        _err(e)
    when = (" sofort" if secs == 0 else f" in {secs} s") if act in ("restart", "shutdown") else ""
    pklog.info("system", f"Aktion '{act}'{when} auf {c['name']} ausgeführt.", user=user["username"], computer_id=cid)
    return {"output": (out + "\n" + err).strip()}


# --- Collections ----------------------------------------------------------------------
@app.get("/api/collections")
def api_collections(user=U):
    rows = db.q("SELECT * FROM collections ORDER BY builtin DESC, sort, name COLLATE NOCASE")
    mine = access.computer_ids(user)  # OU admin: count of only their computers
    for r in rows:
        r["editable"] = not r["builtin"] and access.can_edit_collection(user, r)
        # OU admin: rules of their own collections only (foreign ones would reveal names/OUs of other scopes)
        r["filters"] = collections_.normalize(r["filters"], r["match"]) if mine is None or r["editable"] else []
        if r["type"] == "folder":
            r["count"] = None
        elif mine is None:
            r["count"] = collections_.count(r["id"])
        else:
            try:
                r["count"] = len(set(collections_.member_ids(r["id"])) & mine)
            except Exception:
                r["count"] = 0
    if mine is None:  # 2.69.1: OU/group no longer in the AD, but still used: where, and what probably replaces it
        gone = {r["id"] for r in rows if r.get("ad_kind") == "gone"}
        for r in rows:
            if r["parent_id"] in gone:
                r["gone"] = ad.gone_info(r["id"])
    if mine is not None:
        vis = _visible_collections(user, rows, counts={r["id"]: r["count"] for r in rows})
        rows = [r for r in rows if r["id"] in vis]
    return rows


@app.get("/api/collections/schema")
def api_collection_schema(user=U):
    return collections_.schema()


@app.get("/api/collections/values")
def api_collection_values(table: str, column: str, q: str = "", limit: int = 40, user=U):
    try:
        return collections_.values(table, column, q, max(1, min(int(limit), 500)), scope=access.sql_in(user, "c.id"))
    except ValueError as e:
        _err(e)


def _coll_data(data):
    t = data.get("type", "dynamic")
    if t not in ("dynamic", "static", "folder"):
        _err("Ungültiger Typ")
    name = (data.get("name") or "").strip()
    if not name:
        _err("Name fehlt")
    flt = collections_.normalize(data.get("filters") or [], data.get("match", "all"))
    if t == "dynamic":
        try:
            w, p = collections_.build(flt)
            if len(w) > collections_.MAX_SQL:
                raise ValueError("Filter zu umfangreich (zu viele verschachtelte Sammlungsverweise) – bitte vereinfachen.")
            db.val(f"SELECT COUNT(*) FROM computers c WHERE {w}", p)
        except Exception as e:
            _err(e)
    return (name, data.get("parent_id") or None, t, flt.get("match", "all"),
            json.dumps(flt, ensure_ascii=False), data.get("description") or "")


def _coll_scope(user, data, cid=None):
    """2.30: OU admin - parent folder only an own collection (or top level), "ist Mitglied von" (is member of) only
    collections they see. The content stays limited to the computers of their tenant anyway (where_for)."""
    if not access.scoped(user):
        return
    par = data.get("parent_id")
    if par not in (None, "", 0, "0"):
        prow = db.q1("SELECT * FROM collections WHERE id=?", (int(par),))
        if not prow or not access.can_edit_collection(user, prow):
            raise HTTPException(403, "Ablegen nur in Ihren eigenen Ordnern oder auf der obersten Ebene.")
    refs = collections_._tree_refs(collections_.normalize(data.get("filters") or [], data.get("match", "all")), set())
    vis = _visible_collections(user) or set()
    if refs - vis:
        raise HTTPException(403, "„Ist Mitglied von“ ist nur mit Sammlungen möglich, die Sie sehen.")


def _own_tenant_col(user, data):
    """Tenant that owns a new collection of an OU admin (None = main admin, central)."""
    if not access.scoped(user):
        return None
    par = data.get("parent_id")
    if par not in (None, "", 0, "0"):
        t = db.val("SELECT tenant_id FROM collections WHERE id=?", (int(par),))
        if t:
            return access.own_tenant_for(user, t)
    return access.own_tenant_for(user, data.get("tenant_id"))


@app.post("/api/collections")
def api_collection_create(data: dict = Body(...), user=U):
    _coll_scope(user, data)
    tid = _own_tenant_col(user, data)
    cid = db.ex("INSERT INTO collections(name, parent_id, type, match, filters, description, tenant_id) VALUES(?,?,?,?,?,?,?)",
                _coll_data(data) + (tid,))
    if tid:
        pklog.info("system", f"Sammlung '{data.get('name')}' angelegt (Mandant #{tid}).", user=user["username"])
    return {"id": cid}


@app.put("/api/collections/{cid}")
def api_collection_update(cid: int, data: dict = Body(...), user=U):
    if db.val("SELECT builtin FROM collections WHERE id=?", (cid,)):
        _err("Standardsammlungen können nicht geändert werden.")
    if data.get("parent_id") and (int(data["parent_id"]) == cid or int(data["parent_id"]) in _descendants(cid)):
        _err("Ungültiger übergeordneter Ordner")
    _coll_scope(user, data, cid)
    try:
        collections_.check_cycle(cid, collections_.normalize(data.get("filters") or [], data.get("match", "all")),
                                 data.get("parent_id"))
    except ValueError as e:
        _err(e)
    values = _coll_data(data)
    before = collections_.broken(collections_.dependents(cid))
    try:
        with db.tx():  # Collections that build on this one must not break as a result - otherwise roll back
            db.ex("UPDATE collections SET name=?, parent_id=?, type=?, match=?, filters=?, description=? WHERE id=?", values + (cid,))
            collections_.check_dependents(cid, before)
    except ValueError as e:
        _err(e)
    collections_.invalidate()
    return {"ok": True}


@app.delete("/api/collections/{cid}")
def api_collection_delete(cid: int, user=U):
    if db.val("SELECT builtin FROM collections WHERE id=?", (cid,)):
        _err("Standardsammlungen können nicht gelöscht werden.")
    ids = [cid] + _descendants(cid)
    if any(db.val("SELECT builtin FROM collections WHERE id=?", (i,)) for i in ids):
        _err("Enthält Standard- oder AD-Sammlungen und kann nicht gelöscht werden.")
    if access.scoped(user) and not all(access.can_edit_collection(user, db.q1("SELECT * FROM collections WHERE id=?", (i,)))
                                       for i in ids):
        raise HTTPException(403, "Enthält Sammlungen, die nur ein Hauptadmin löschen darf.")
    if any(i in access.tenant_cols(t) for t in db.q("SELECT collection_id, collection_ids FROM tenants") for i in ids):
        _err("Ist einem Mandanten zugeordnet und kann deshalb nicht gelöscht werden – bitte zuerst beim Mandanten entfernen.")
    used = collections_.used_by(ids, exclude_self=True)
    if used:
        _err("Wird noch verwendet und kann deshalb nicht gelöscht werden: " + ", ".join(used[:6])
             + (f" und {len(used) - 6} weitere" if len(used) > 6 else "") + ". Bitte dort zuerst entfernen.")
    with db.tx():
        for i in reversed(ids):
            db.ex("DELETE FROM collections WHERE id=?", (i,))
    return {"ok": True, "deleted": len(ids)}


def _descendants(cid):
    out, todo = [], [cid]
    while todo:
        cur = todo.pop()
        for r in db.q("SELECT id FROM collections WHERE parent_id=?", (cur,)):
            out.append(r["id"])
            todo.append(r["id"])
    return out


@app.post("/api/collections/{cid}/replace")
def api_collection_replace(cid: int, data: dict = Body(...), user=U):
    """2.69.1: an OU/group that no longer exists in the AD: everything that uses its collection uses the target from now on."""
    if access.scoped(user):
        raise HTTPException(403)
    col = db.q1("SELECT * FROM collections WHERE id=?", (cid,))
    if not col or not ad.gone_info(cid):
        _err("Diese Sammlung kann nicht ersetzt werden – es gibt ihre OU oder Gruppe im AD noch.")
    dst = db.q1("SELECT * FROM collections WHERE id=?", (int(data.get("target") or 0),))
    if not dst or dst["type"] == "folder" or dst["id"] == cid or ad.gone_info(dst["id"]):
        _err("Bitte eine andere Sammlung auswählen.")
    if dst["id"] in collections_.dependents(cid):
        _err("Die ausgewählte Sammlung baut selbst auf der alten auf. Bitte eine andere auswählen.")
    with db.tx():
        collections_.replace_refs(cid, dst["id"])
        db.ex("DELETE FROM collections WHERE id=?", (cid,))
        db.ex("DELETE FROM collections WHERE ad_kind='gone' AND id NOT IN (SELECT parent_id FROM collections WHERE parent_id IS NOT NULL)")
    collections_.invalidate()
    access.flush()
    pklog.info("ad", f"Sammlung „{col['name']}“ (nicht mehr im AD) überall ersetzt durch „{dst['name']}“.", user=user["username"])
    return {"ok": True}


@app.post("/api/collections/{cid}/move")
def api_collection_move(cid: int, data: dict = Body(...), user=U):
    """Move into a folder/collection (parent_id=None: top level), optionally before another collection."""
    col = db.q1("SELECT * FROM collections WHERE id=?", (cid,))
    if not col:
        raise HTTPException(404)
    if col["builtin"]:
        _err("Standard- und AD-Sammlungen können nicht verschoben werden – bitte kopieren und einfügen.")
    parent = data.get("parent_id") or None
    if parent is not None:
        parent = int(parent)
        prow = db.q1("SELECT id, builtin, ad_kind FROM collections WHERE id=?", (parent,))
        if not prow:
            _err("Ziel nicht gefunden")
        if parent == cid or parent in _descendants(cid):
            _err("Eine Sammlung kann nicht in sich selbst verschoben werden.")
        if prow["builtin"]:
            _err("In Standard- und AD-Sammlungen kann nichts verschoben werden.")
    _coll_scope(user, {"parent_id": parent})
    before = collections_.broken(collections_.dependents(cid))
    with db.tx():
        db.ex("UPDATE collections SET parent_id=? WHERE id=?", (parent, cid))
        try:
            collections_.check_dependents(cid, before)  # below a collection, its filter counts too
        except ValueError as e:
            _err(e)
        before = data.get("before_id")
        sibs = [r["id"] for r in db.q("SELECT id FROM collections WHERE builtin=0 AND "
                                      + ("parent_id IS NULL" if parent is None else "parent_id=?")
                                      + " AND id != ? ORDER BY sort, name COLLATE NOCASE",
                                      ((cid,) if parent is None else (parent, cid)))]
        pos = sibs.index(int(before)) if before and int(before) in sibs else len(sibs)
        sibs.insert(pos, cid)
        for i, sid in enumerate(sibs):
            db.ex("UPDATE collections SET sort=? WHERE id=?", (100 + i, sid))
    collections_.invalidate()
    access.flush()  # Audit 2.29: recompute tenant membership immediately
    return {"ok": True}


def _copy_collection(cid, parent, depth=0, rename=True, tenant=None, vis=None, only=None, user=None):
    """tenant/vis/only (2.30, OU admin): the copy belongs to the tenant, only visible sub-items, static members only
    own computers."""
    col = db.q1("SELECT * FROM collections WHERE id=?", (cid,))
    if not col or depth > 20 or (vis is not None and cid not in vis):
        return None
    name = col["name"] + (" (Kopie)" if rename else "")
    filters = col["filters"]
    if col.get("ad_kind") and col["type"] == "dynamic":
        filters = json.dumps(collections_.normalize(filters, col["match"]), ensure_ascii=False)
    if vis is not None and col["type"] == "dynamic":
        # do not take over rules that refer to collections the OU admin cannot see
        if collections_._tree_refs(collections_.normalize(filters, col["match"]), set()) - vis:
            filters = json.dumps(collections_.normalize([], "all"), ensure_ascii=False)
        # 2.32.5: the list does not show the OU admin rules of foreign collections (main admin, other tenants) - the copy
        # must not reveal them either (computer names, OUs, IP ranges of other tenants): instead "ist Mitglied von" (is member of)
        elif user is not None and not access.can_edit_collection(user, col):
            filters = json.dumps(collections_.normalize(
                [{"type": "cond", "table": "computer", "column": "collection", "op": "in", "value": str(cid)}], "all"), ensure_ascii=False)
    new = db.ex("INSERT INTO collections(name, parent_id, type, match, filters, description, builtin, sort, tenant_id) "
                "VALUES(?,?,?,?,?,?,0,?,?)", (name, parent, col["type"], col["match"], filters, col.get("description"),
                                              (col.get("sort") or 100) + 1, tenant if tenant else col.get("tenant_id")))
    if col["type"] == "static":
        for r in db.q("SELECT computer_id FROM collection_members WHERE collection_id=?", (cid,)):
            if only is None or r["computer_id"] in only:
                db.ex("INSERT INTO collection_members(collection_id, computer_id) VALUES(?,?)", (new, r["computer_id"]))
    for ch in db.q("SELECT id FROM collections WHERE parent_id=? ORDER BY sort, name", (cid,)):
        _copy_collection(ch["id"], new, depth + 1, rename=False, tenant=tenant, vis=vis, only=only, user=user)
    return new


@app.post("/api/collections/{cid}/duplicate")
def api_collection_duplicate(cid: int, data: dict = Body(default={}), user=U):
    """Copy including sub-items (also of default and AD collections) - for "Duplizieren" and "Kopieren/Einfügen"."""
    col = db.q1("SELECT * FROM collections WHERE id=?", (cid,))
    if not col:
        raise HTTPException(404)
    if "parent_id" in data:
        parent = int(data["parent_id"]) if data.get("parent_id") else None
    else:
        parent = None if col["builtin"] else col["parent_id"]
    if parent is not None:
        prow = db.q1("SELECT builtin FROM collections WHERE id=?", (parent,))
        if not prow:
            _err("Ziel nicht gefunden")
        if prow["builtin"]:
            parent = None
        if parent == cid or parent in _descendants(cid):
            _err("Eine Sammlung kann nicht in sich selbst eingefügt werden.")
    tenant = vis = only = None
    if access.scoped(user):
        # 2.30: OU admin - a copy (also of a main admin collection, as a template) belongs to their tenant
        if not access.may_build(user):
            raise HTTPException(403, "Eigene Sammlungen sind für Ihren Mandanten nicht freigegeben.")
        prow = db.q1("SELECT * FROM collections WHERE id=?", (parent,)) if parent else None
        if prow and not access.can_edit_collection(user, prow):
            parent = None
        tenant = _own_tenant_col(user, {"parent_id": parent, "tenant_id": col.get("tenant_id")})
        vis, only = _visible_collections(user) or set(), access.computer_ids(user)
    with db.tx():
        new = _copy_collection(cid, parent, tenant=tenant, vis=vis, only=only, user=user if vis is not None else None)
    pklog.info("system", f"Sammlung '{col['name']}' kopiert.", user=user["username"])
    return {"id": new}


@app.post("/api/collections/{cid}/rename")
def api_collection_rename(cid: int, data: dict = Body(...), user=U):
    if db.val("SELECT builtin FROM collections WHERE id=?", (cid,)):
        _err("Standard- und AD-Sammlungen können nicht umbenannt werden.")
    name = (data.get("name") or "").strip()
    if not name:
        _err("Name fehlt")
    db.ex("UPDATE collections SET name=? WHERE id=?", (name[:200], cid))
    return {"ok": True}


@app.post("/api/collections/{cid}/members")
def api_collection_members(cid: int, data: dict = Body(...), user=U):
    if db.val("SELECT type FROM collections WHERE id=?", (cid,)) != "static":
        _err("Mitglieder können nur zu statischen Sammlungen hinzugefügt werden.")
    access.check_ids(user, data.get("add"))  # 2.30: OU admin - only their own computers
    with db.tx():
        for i in data.get("add") or []:
            db.ex("INSERT OR IGNORE INTO collection_members(collection_id, computer_id) VALUES(?,?)", (cid, int(i)))
        for i in data.get("remove") or []:
            db.ex("DELETE FROM collection_members WHERE collection_id=? AND computer_id=?", (cid, int(i)))
    collections_.invalidate()
    access.flush()  # Audit 2.29: recompute tenant membership immediately
    return {"ok": True}


@app.post("/api/collections/preview")
def api_collection_preview(data: dict = Body(...), user=U):
    try:
        _coll_scope(user, {"filters": data.get("filters"), "match": data.get("match", "all")})
        w, p = collections_.build(data.get("filters") or [], data.get("match", "all"))
        sw, sp = access.sql_in(user, "c.id")  # 2.30: OU admin - only their own computers
        w, p = f"({w}) AND {sw}", list(p) + list(sp)
        rows = db.q(f"""SELECT c.id, c.name, COALESCE(c.os_name, c.ad_os) os, c.online FROM computers c
                        WHERE {w} ORDER BY c.name LIMIT 200""", p)
        return {"count": db.val(f"SELECT COUNT(*) FROM computers c WHERE {w}", p, 0), "sample": rows}
    except Exception as e:
        _err(e)


# --- Software -------------------------------------------------------------------------
@app.get("/api/software")
def api_software(collection: int = 0, user=U):
    where, params = ("1=1", [])
    sw, sp = access.sql_in(user, "c.id")
    if collection:
        try:
            where, params = collections_.where_for(collection)
        except ValueError as e:
            _err(e)
    rows = db.q(f"""SELECT s.name, MAX(s.publisher) publisher, COUNT(DISTINCT s.computer_id) installs,
                    COUNT(DISTINCT s.version) versions, MAX(s.winget_id) winget_id, MAX(s.winget_latest) winget_latest,
                    SUM(s.outdated) outdated, MAX(o.ignore) ignored, MAX(COALESCE(s.excluded, 0)) excluded
                    FROM software s JOIN computers c ON c.id=s.computer_id
                    LEFT JOIN winget_overrides o ON o.name = s.name
                    WHERE {where} AND {sw} GROUP BY s.name ORDER BY s.name COLLATE NOCASE""", params + sp)
    # 2.65.0: switches in the overview - in the winget cache? excluded by a rule for exactly this program?
    cache = {} if access.scoped(user) else {r["w"]: r["id"] for r in db.q("SELECT lower(winget_id) w, id FROM winget_cache")}
    own = {r["p"] for r in db.q("SELECT lower(pattern) p FROM update_exclusions WHERE field='name' AND COALESCE(disabled, 0) = 0")}
    for r in rows:
        r["cache_id"] = cache.get((r.get("winget_id") or "").lower())
        r["excl_own"] = 1 if (r["name"] or "").lower() in own else 0
    return rows


@app.get("/api/software/winget-ids")
def api_software_winget_ids(user=U):
    """2.38.6: programs installed in the environment with a sure winget assignment - for picking winget IDs in a
    schedule (instead of typing them). Only computers the user may see; outdated ones first."""
    sw, sp = access.sql_in(user, "c.id")
    return {"items": db.q(f"""SELECT s.winget_id, MAX(s.name) name, COUNT(DISTINCT s.computer_id) n, SUM(s.outdated) outdated
                    FROM software s JOIN computers c ON c.id=s.computer_id
                    WHERE s.winget_id IS NOT NULL AND s.winget_id != '' AND COALESCE(s.excluded, 0)=0
                      AND COALESCE(s.winget_sure, 1)=1 AND {sw}
                    GROUP BY lower(s.winget_id) ORDER BY SUM(s.outdated) DESC, n DESC, name COLLATE NOCASE LIMIT 2000""", sp)}


@app.get("/api/software/detail")
def api_software_detail(name: str, user=U):
    sw, sp = access.sql_in(user, "c.id")
    return {
        "computers": db.q(f"""SELECT c.id, c.name, c.online, c.os_build, s.version, s.arch, s.scope, s.install_date, s.outdated,
                             s.winget_id, s.winget_latest FROM software s JOIN computers c ON c.id=s.computer_id
                             WHERE s.name=? AND {sw} ORDER BY c.name""", [name] + sp),
        "override": db.q1("SELECT * FROM winget_overrides WHERE name=?", (name,)),
        "exclusion": _exclusion_for(name),
        "update_package": _update_pkg_info(_winget_of(name)),
    }


def _winget_of(name):
    ov = db.q1("SELECT winget_id, ignore FROM winget_overrides WHERE name=?", (name,))
    if ov and (ov["ignore"] or ov["winget_id"]):
        return None if ov["ignore"] else ov["winget_id"]
    return db.val("SELECT MAX(winget_id) FROM software WHERE name=?", (name,))


def _update_pkg_info(wid):
    """2.41: own update package of a winget ID - {winget_id, package_id, package} (package None = standard)."""
    if not wid:
        return None
    r = db.q1("""SELECT u.package_id, u.set_by, u.set_at, p.name, p.tenant_id FROM winget_update_packages u
                 LEFT JOIN packages p ON p.id=u.package_id WHERE u.winget_id=?""", (wid,))
    ok = bool(r and r["name"] is not None and r["tenant_id"] is None)
    return {"winget_id": wid, "package_id": r["package_id"] if ok else None, "package": r["name"] if ok else None,
            "set_by": r["set_by"] if ok else None, "set_at": r["set_at"] if ok else None,
            "missing": bool(r and not ok)}


@app.get("/api/winget/update-packages")
def api_winget_update_packages(user=U):
    return {"items": db.q("""SELECT u.winget_id, u.package_id, p.name package, u.set_by, u.set_at FROM winget_update_packages u
                             LEFT JOIN packages p ON p.id=u.package_id ORDER BY u.winget_id COLLATE NOCASE""")}


@app.post("/api/winget/update-package")
def api_winget_update_package(data: dict = Body(...), user=U):
    """2.41: updates of a winget ID (Auto-Update schedules, "Aktualisieren") with an own package instead of
    winget upgrade / the winget cache - e.g. uninstall first, then install cleanly. package_id empty = standard."""
    wid = str(data.get("winget_id") or "").strip()
    if not util.WINGET_ID_RE.match(wid):
        _err("Ungültige winget-ID")
    pid = data.get("package_id")
    if not pid:
        db.ex("DELETE FROM winget_update_packages WHERE winget_id=?", (wid,))
        pklog.info("winget", f"Updates für {wid}: wieder Standard (winget upgrade bzw. winget-Cache).", user=user["username"])
        return {"ok": True}
    row = db.q1("SELECT id, name, tenant_id FROM packages WHERE id=?", (int(pid),))
    if not row:
        _err("Paket nicht gefunden")
    if row["tenant_id"] is not None:
        _err("Pakete eines Mandanten können nicht für Updates aller Computer verwendet werden.")
    db.ex("""INSERT INTO winget_update_packages(winget_id, package_id, set_by, set_at) VALUES(?,?,?,?)
             ON CONFLICT(winget_id) DO UPDATE SET package_id=excluded.package_id, set_by=excluded.set_by, set_at=excluded.set_at""",
          (wid, row["id"], user["username"], util.now()))
    pklog.info("winget", f"Updates für {wid}: mit Paket „{row['name']}“ statt winget upgrade.", user=user["username"])
    return {"ok": True}


def _exclusion_for(name):
    r = db.q1("SELECT name, publisher, MAX(winget_id) winget_id FROM software WHERE name=? GROUP BY name", (name,))
    hit = winget.excluded_by(name, r["publisher"] if r else "", r["winget_id"] if r else "") if r else None
    return {k: v for k, v in hit.items() if not k.startswith("_")} if hit else None


@app.post("/api/software/update")
def api_software_update(data: dict = Body(...), user=U):
    """Multi-selection in the software overview: update all outdated installations of the selected programs via
    winget (one deployment per winget ID; optionally only specific computers)."""
    names = [n for n in data.get("names") or [] if isinstance(n, str)]
    only = set(access.check_ids(user, data.get("computer_ids")))
    mine = access.computer_ids(user)
    if not names:
        _err("Keine Programme ausgewählt.")
    groups, skipped = {}, []
    for nm in names:
        rows = db.q("""SELECT s.computer_id, s.winget_id FROM software s JOIN computers c ON c.id=s.computer_id
                       WHERE s.name=? AND s.winget_id IS NOT NULL AND (s.outdated=1 OR ?)""",
                    (nm, 1 if only else 0))
        rows = [r for r in rows if (not only or r["computer_id"] in only) and (mine is None or r["computer_id"] in mine)]
        if not rows:
            skipped.append(nm)
        for r in rows:
            groups.setdefault(r["winget_id"], set()).add(r["computer_id"])
    out, n, no_wg = [], 0, 0
    for wid, cids in groups.items():
        up = deploy.update_package(wid)
        if up:
            # 2.41: own update package for this winget ID (current state, all steps)
            try:
                out.append(deploy.update_with_package(up, wid, cids, user["username"]))
            except ValueError as e:
                _err(e)
            n += len(cids)
            continue
        # 2.35: without winget (before 1809 / Server 2019) from the winget cache, otherwise skip
        wg, cache, skip, ce = wingetcache.split(wid, sorted(cids))
        no_wg += len(skip)
        try:
            if cache:
                row, cpkg = wingetcache.package_for(ce)
                out.append(deploy.create(cpkg, cache, user["username"], package_id=row["id"]))
            if wg:
                pkg = deploy.adhoc_winget(wid, "upgrade")
                pkg["name"] = f"Aktualisieren: {wid}"
                pkg["release_bypass"] = True  # 2.36: triggered manually - the latest version, even if deferred
                out.append(deploy.create(pkg, wg, user["username"]))
        except ValueError as e:
            _err(e)
        n += len(wg) + len(cache)
    return {"deployments": out, "skipped": skipped, "computers": n, "no_winget": no_wg}


# --- Exceptions to the up-to-date check -------------------------------------------------------
def _excl_clean(data):
    field = data.get("field") if data.get("field") in winget.EXCL_FIELDS else "name"
    pattern = re.sub(r"\s+", " ", str(data.get("pattern") or "")).strip()
    if not pattern:
        _err("Muster angeben, z. B. „Microsoft Visual C++*“.")
    if pattern.strip("*? ") == "":
        _err("Das Muster würde alle Programme ausnehmen.")
    if re.sub(r"\*+", "*", pattern).count("*") > 12:
        _err("Muster: höchstens 12 Platzhalter *.")
    return field, pattern[:300], str(data.get("note") or "").strip()[:300]


def _excl_matches(field, pattern, limit=200):
    col = {"name": "s.name", "publisher": "s.publisher", "winget_id": "s.winget_id"}[field]
    rows = db.q(f"SELECT {col} v, COUNT(DISTINCT s.computer_id) n FROM software s WHERE {col} IS NOT NULL AND {col} != '' GROUP BY {col}")
    rx = winget.wildcard(pattern)
    hits = [{"value": r["v"], "computers": r["n"]} for r in rows if rx.match(r["v"])]
    hits.sort(key=lambda x: x["value"].lower())
    return hits[:limit], len(hits)


@app.get("/api/software/exclusions")
def api_exclusions(user=U):
    rules = db.q("SELECT * FROM update_exclusions ORDER BY lower(pattern)")
    for r in rules:
        r["field_label"] = winget.EXCL_FIELDS.get(r["field"], r["field"])
        r["matches"] = _excl_matches(r["field"], r["pattern"], 0)[1]
    ignored = db.q("SELECT name, winget_id FROM winget_overrides WHERE ignore=1 ORDER BY name COLLATE NOCASE")
    return {"rules": rules, "ignored": ignored, "fields": [{"key": k, "label": v} for k, v in winget.EXCL_FIELDS.items()]}


@app.post("/api/software/exclusions/preview")
def api_exclusions_preview(data: dict = Body(...), user=U):
    field, pattern, _note = _excl_clean(data)
    hits, total = _excl_matches(field, pattern, 100)
    return {"hits": hits, "total": total}


@app.post("/api/software/exclusions")
def api_exclusions_add(data: dict = Body(...), user=U):
    field, pattern, note = _excl_clean(data)
    if db.val("SELECT 1 FROM update_exclusions WHERE field=? AND lower(pattern)=lower(?)", (field, pattern)):
        _err("Diese Ausnahme gibt es schon.")
    rid = db.ex("INSERT INTO update_exclusions(field, pattern, note, created_by, created_at) VALUES(?,?,?,?,?)",
                (field, pattern, note, user["username"], util.now()))
    winget.exclusions(reload=True)
    scheduler.run_now("rematch")
    pklog.info("winget", f"Ausnahme der Aktualitätsprüfung hinzugefügt: {winget.EXCL_FIELDS[field]} „{pattern}“",
               user=user["username"])
    return {"id": rid}


@app.post("/api/software/exclusion-switch")
def api_exclusion_switch(data: dict = Body(...), user=U):
    """2.65.0: switch "Updates" in the software overview. Off = an exception for exactly this program name (an existing,
    switched-off one is switched on again); on = that exception is switched off. An exception with wildcards or for the
    publisher/winget ID that covers the program stays as it is - the answer names it."""
    _wc_main(user)  # like the exception list: main admins
    name = str(data.get("name") or "").strip()
    if not name or not db.val("SELECT 1 FROM software WHERE name=? LIMIT 1", (name,)):
        _err("Programm nicht gefunden.")
    on = bool(data.get("on"))
    mine = db.q1("SELECT * FROM update_exclusions WHERE field='name' AND lower(pattern)=lower(?)", (name,))
    if not on:
        if mine:
            db.ex("UPDATE update_exclusions SET disabled=0 WHERE id=?", (mine["id"],))
        else:
            db.ex("INSERT INTO update_exclusions(field, pattern, note, created_by, created_at) VALUES('name', ?, ?, ?, ?)",
                  (name[:300], "per Schalter in der Software-Übersicht", user["username"], util.now()))
        pklog.info("winget", f"Ausnahme der Aktualitätsprüfung hinzugefügt: Name „{name}“", user=user["username"])
    elif mine and not mine.get("disabled"):
        db.ex("UPDATE update_exclusions SET disabled=1 WHERE id=?", (mine["id"],))
        pklog.info("winget", f"Ausnahme der Aktualitätsprüfung ausgeschaltet: Name „{name}“", user=user["username"])
    winget.exclusions(reload=True)
    scheduler.run_now("rematch")
    other = _exclusion_for(name)
    return {"ok": True, "excluded": bool(other), "excl_own": 0 if on else 1,
            "rule": {"field_label": winget.EXCL_FIELDS.get(other["field"], other["field"]), "pattern": other["pattern"]} if other else None}


@app.post("/api/software/exclusions/{rid}/active")
def api_exclusions_active(rid: int, data: dict = Body(...), user=U):
    """2.65.0: switch an exception off for a while (without deleting it) and on again."""
    r = db.q1("SELECT * FROM update_exclusions WHERE id=?", (rid,))
    if not r:
        raise HTTPException(404, "Ausnahme nicht gefunden")
    on = bool(data.get("on"))
    db.ex("UPDATE update_exclusions SET disabled=? WHERE id=?", (0 if on else 1, rid))
    winget.exclusions(reload=True)
    scheduler.run_now("rematch")
    label = winget.EXCL_FIELDS.get(r["field"], r["field"])
    if on:
        pklog.info("winget", f"Ausnahme der Aktualitätsprüfung eingeschaltet: {label} „{r['pattern']}“", user=user["username"])
    else:
        pklog.info("winget", f"Ausnahme der Aktualitätsprüfung ausgeschaltet: {label} „{r['pattern']}“", user=user["username"])
    return {"ok": True, "active": on}


@app.delete("/api/software/exclusions/{rid}")
def api_exclusions_delete(rid: int, user=U):
    r = db.q1("SELECT * FROM update_exclusions WHERE id=?", (rid,))
    if not r:
        raise HTTPException(404, "Ausnahme nicht gefunden")
    db.ex("DELETE FROM update_exclusions WHERE id=?", (rid,))
    winget.exclusions(reload=True)
    scheduler.run_now("rematch")
    pklog.info("winget", f"Ausnahme der Aktualitätsprüfung entfernt: {winget.EXCL_FIELDS.get(r['field'], r['field'])} „{r['pattern']}“",
               user=user["username"])
    return {"ok": True}


@app.post("/api/software/override")
def api_software_override(data: dict = Body(...), user=U):
    name = (data.get("name") or "").strip()
    wid = (data.get("winget_id") or "").strip()
    ignore = 1 if data.get("ignore") else 0
    if not name:
        _err("Name fehlt")
    if data.get("remove"):
        db.ex("DELETE FROM winget_overrides WHERE name=?", (name,))
    else:
        if wid and not util.WINGET_ID_RE.match(wid):
            _err("Ungültige winget-ID")
        db.ex("INSERT INTO winget_overrides(name, winget_id, ignore) VALUES(?,?,?) "
              "ON CONFLICT(name) DO UPDATE SET winget_id=excluded.winget_id, ignore=excluded.ignore", (name, wid, ignore))
    winget.overrides(reload=True)
    scheduler.run_now("rematch")
    pklog.info("winget", f"Zuordnung für '{name}' geändert: {wid or '-'}{' (ignoriert)' if ignore else ''}",
               user=user["username"])
    return {"ok": True}


# --- 2.35: winget cache (main admins only; "ready" for everyone - only shows which winget IDs are available) ----------
def _wc_main(user):
    if access.scoped(user):
        raise HTTPException(403, "Nur für Hauptadmins.")


def _wc_view():
    pkr = {r["id"]: r for r in db.q("SELECT * FROM packages WHERE id IN (SELECT package_id FROM winget_cache)")}
    rows = []
    for e in wingetcache.entries():
        d = dict(e)
        d["status_text"] = wingetcache.STATUS.get(e["status"], e["status"])
        pr = pkr.get(e["package_id"])
        d["package_name"] = pr["name"] if pr else None
        if pr:  # 2.65.0: switch for the Windows notification of the cache package
            d["notify_mode"], d["notify_effective"], _d = _notify_state(deploy.row_to_package(pr))
        wp = winget.package(e["winget_id"])
        sup = winget.superseded_by(wp) if wp else None
        if sup:  # 2.68.7: e.g. ...DesktopRuntime.8.x86 stopped at 8.0.25 - the common ID goes on
            d["superseded_by"] = sup["id"]
            d["message"] = (f"Von Microsoft nicht mehr aktualisiert – abgelöst durch {sup['id']} ({sup['latest']}). "
                            "Eintrag kann entfernt werden; die Programme sind jetzt dieser ID zugeordnet.")
        rows.append(d)
    return {"entries": rows, "folder": wingetcache.folder_root(), "locale": db.setting("winget_cache_locale"),
            "max_mb": db.setting("winget_cache_max_mb"), "auto": db.setting("winget_cache_auto"),
            "all": db.setting("winget_cache_all"),
            "archs": wingetcache.ARCHS, **wingetcache.status()}


@app.get("/api/wingetcache")
def api_wc_list(user=U):
    _wc_main(user)
    return _wc_view()


@app.get("/api/wingetcache/ready")
def api_wc_ready(user=U):
    return {"ids": sorted(wingetcache.ready())}


@app.get("/api/wingetcache/suggest")
def api_wc_suggest(user=U):
    """Suggestions: winget IDs installed on computers without winget (outdated first), not yet in the cache."""
    _wc_main(user)
    have = {e["winget_id"].lower() for e in wingetcache.entries()}
    rows = db.q(f"""SELECT s.winget_id, MAX(s.name) name, COUNT(DISTINCT s.computer_id) n, SUM(s.outdated) outdated
                    FROM software s JOIN computers c ON c.id=s.computer_id
                    WHERE s.winget_id IS NOT NULL AND COALESCE(s.excluded, 0)=0 AND COALESCE(s.winget_sure, 1)=1
                      AND c.os_build IS NOT NULL AND c.os_build != '' AND CAST(c.os_build AS INTEGER) < {deploy.WINGET_MIN_BUILD}
                    GROUP BY lower(s.winget_id) ORDER BY SUM(s.outdated) DESC, n DESC, name COLLATE NOCASE LIMIT 200""")
    return {"items": [r for r in rows if r["winget_id"].lower() not in have]}


@app.post("/api/wingetcache")
def api_wc_add(data: dict = Body(...), user=U):
    _wc_main(user)
    ids, errors = [], []
    for wid in (data.get("winget_ids") or [data.get("winget_id")])[:100]:
        try:
            ids.append(wingetcache.add(wid, data.get("arch") or "x64", user["username"]))
        except wingetcache.CacheError as e:
            errors.append(f"{wid}: {e}")
    if not ids and errors:
        _err("; ".join(errors[:5]))
    # if a check is already running, it picks up new entries at the end
    scheduler._bg("wingetcache", lambda: wingetcache.refresh_all(user["username"], ids=set(ids)))
    return {"ids": ids, "errors": errors, **_wc_view()}


@app.post("/api/wingetcache/refresh")
def api_wc_refresh(data: dict = Body(default={}), user=U):
    _wc_main(user)
    ids = {int(x) for x in (data or {}).get("ids") or [] if str(x).isdigit()} or None
    if wingetcache.status()["running"]:
        _err("Der winget-Cache wird gerade geprüft – bitte warten.")
    scheduler._bg("wingetcache", lambda: wingetcache.refresh_all(user["username"], ids=ids, force=bool((data or {}).get("force"))))
    return {"ok": True}


# --- 2.36: approval of new winget versions (main admins only) ---------------------------------------------------------
@app.get("/api/wingetrelease")
def api_wr_list(user=U):
    _wc_main(user)
    from . import wingetrelease
    return wingetrelease.overview()


@app.post("/api/wingetrelease/{action}")
def api_wr_set(action: str, data: dict = Body(...), user=U):
    _wc_main(user)
    from . import wingetrelease
    status = {"approve": "approved", "block": "blocked", "reset": ""}.get(action)
    if status is None:
        _err("Unbekannte Aktion.")
    try:
        t = wingetrelease.set_status(data.get("winget_id"), data.get("version"), status, user["username"])
    except ValueError as e:
        _err(e)
    # Approved or blocked -> the winget cache then downloads the matching version
    e = db.q1("SELECT id FROM winget_cache WHERE winget_id=?", (str(data.get("winget_id") or ""),))
    if e and db.setting("winget_cache_auto") and not wingetcache.status()["running"]:
        scheduler._bg("wingetcache", lambda: wingetcache.refresh_all(user["username"], ids={e["id"]}))
    return t


@app.delete("/api/wingetcache/{eid}")
def api_wc_remove(eid: int, user=U):
    _wc_main(user)
    try:
        return {**wingetcache.remove(eid, user["username"]), **_wc_view()}
    except wingetcache.CacheError as e:
        _err(e)


@app.put("/api/wingetcache/{eid:int}")
def api_wc_entry(eid: int, data: dict = Body(...), user=U):
    """2.35.3: per entry "do not require the catalog checksum" - then re-check right away."""
    _wc_main(user)
    try:
        if "ignore_hash" in data:
            wingetcache.set_ignore_hash(eid, bool(data.get("ignore_hash")), user["username"])
    except wingetcache.CacheError as e:
        _err(e)
    scheduler._bg("wingetcache", lambda: wingetcache.refresh_all(user["username"], ids={eid}))
    return _wc_view()


@app.put("/api/wingetcache/settings")
def api_wc_settings(data: dict = Body(...), user=U):
    _wc_main(user)
    try:
        if "folder" in data:
            wingetcache.set_folder(data.get("folder"), user["username"])
        if "locale" in data:
            loc = str(data.get("locale") or "").strip()
            if not re.match(r"^[a-zA-Z]{2,3}(-[A-Za-z0-9]{2,8})?$", loc):
                raise wingetcache.CacheError("Sprache als Kürzel angeben, z. B. de-DE oder en-US.")
            db.set_setting("winget_cache_locale", loc)
        if "max_mb" in data:
            mb = int(data.get("max_mb") or 0)
            if not 16 <= mb <= 20000:
                raise wingetcache.CacheError("Größte Installer-Datei: 16 bis 20000 MB.")
            db.set_setting("winget_cache_max_mb", mb)
        if "auto" in data:
            db.set_setting("winget_cache_auto", 1 if data.get("auto") else 0)
        if "all" in data:
            db.set_setting("winget_cache_all", 1 if data.get("all") else 0)
    except (ValueError, wingetcache.CacheError, repofiles.RepoError) as e:
        _err(e)
    pklog.info("winget", "Einstellungen des winget-Caches geändert.", user=user["username"])
    return _wc_view()


@app.get("/api/wingetcache/orphans")
def api_wc_orphans(user=U):
    _wc_main(user)
    try:
        return {"folders": wingetcache.orphans(), "folder": wingetcache.folder_root()}
    except Exception as e:
        _err(e)


@app.post("/api/wingetcache/cleanup")
def api_wc_cleanup(user=U):
    _wc_main(user)
    return {"removed": wingetcache.cleanup(user["username"])}


# --- winget ---------------------------------------------------------------------------
@app.get("/api/winget/status")
def api_winget_status(user=U):
    return winget.status()


@app.get("/api/winget/bootstrap")
def api_winget_boot_status(user=U):
    _wc_main(user)
    from . import wingetboot
    return wingetboot.status()


@app.post("/api/winget/bootstrap/refresh")
def api_winget_boot_refresh(user=U):
    """2.37: Download the App Installer (winget) for computers without winget into the repository now."""
    _wc_main(user)
    from . import wingetboot
    try:
        return {"message": wingetboot.refresh(user["username"], force=True), **wingetboot.status()}
    except wingetboot.BootError as e:
        _err(str(e))


@app.post("/api/winget/refresh")
def api_winget_refresh(user=U):
    scheduler.run_now("winget")
    return {"ok": True}


@app.post("/api/winget/upload")
async def api_winget_upload(request: Request, user=U):
    import tempfile
    from starlette.concurrency import run_in_threadpool
    limit = 300 * 1024 * 1024
    fd, tmp = tempfile.mkstemp(prefix="upload-", suffix=".msix", dir=config.WINGET_DIR)
    size = 0
    try:
        # Write to disk in chunks (not everything in memory) and limit the size
        with os.fdopen(fd, "wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    _err("Datei zu groß (höchstens 300 MB).")
                await run_in_threadpool(f.write, chunk)
        if size < 1000:
            _err("Leere Datei")
        try:
            # Unpacking and reconciliation run in the thread pool so the UI and remote sessions do not freeze
            await run_in_threadpool(winget.install_msix, tmp)
        except Exception as e:
            _err(e)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    pklog.info("winget", "winget-Index manuell hochgeladen.", user=user["username"])
    return winget.status()


@app.get("/api/winget/search")
def api_winget_search(q: str = "", user=U):
    return winget.search(q)


# --- Packages -----------------------------------------------------------------------------
def _pkg_values(data, pid=None, user=None):
    try:
        p = steps.clean_package(data)
        steps.check_nesting(pid, p)
    except ValueError as e:
        _err(e)
    access.check_nested(user, p["steps"], p.get("tenant_id"))  # nested: only central ones or those of the same tenant
    if not p.get("tenant_id"):
        # 2.27: central packages never with files from a tenant folder - its admins could change them or
        # put something next to them that would then run on all computers
        tf = [(t["name"], integrity.key(t["repo_folder"])) for t in db.q("SELECT name, repo_folder FROM tenants WHERE COALESCE(repo_folder, '') != ''")]
        for _k, st in steps.iter_steps({"steps": p["steps"]}):
            paths = [st.get("folder") or ""] if st.get("type") == "install" and st.get("source") == "file" else (
                [st.get("source") or ""] if st.get("type") == "filecopy" else [])
            for pth in paths:
                k = integrity.key(pth)
                for tn, f in tf:
                    if k and f and (k == f or k.startswith(f + "\\")):
                        _err(f"Zentrale Pakete dürfen keine Dateien aus dem Ordner von Mandant „{tn}“ benutzen ({pth}) – "
                             "bitte die Dateien in einen zentralen Ordner legen oder das Paket dem Mandanten zuordnen.")
    if access.scoped(user):
        # 2.39: the account comes from the settings for everyone (main admins and OU admins alike) - see steps.RUN_AS
        # 2.29.1: custom code (command, PowerShell, custom uninstall command) only if allowed for the tenant -
        # steps taken over unchanged (e.g. written by a main admin) remain possible
        if not access.may_script(user, p.get("tenant_id")):
            old = db.q1("SELECT steps FROM packages WHERE id=?", (pid,)) if pid else None
            had = [_script_sig(st) for _k, st in steps.iter_steps(steps.normalize({"steps": old["steps"]}))] if old else []
            for _k, st in steps.iter_steps(p):
                sig = _script_sig(st)
                if sig is None:
                    continue
                if sig in had:
                    had.remove(sig)
                    continue
                raise HTTPException(403, "Befehls- und PowerShell-Schritte (und eigene Deinstallationsbefehle) sind für Ihren "
                                         "Mandanten nicht freigegeben. Skripte bitte als Datei (.ps1/.cmd) in Ihren "
                                         "Repository-Ordner legen und mit „Installieren“ ausführen – oder einen Hauptadmin fragen.")
        # Files from the repository only with a repository folder of the tenant (otherwise every folder would be reachable)
        if not (db.val("SELECT repo_folder FROM tenants WHERE id=?", (p.get("tenant_id") or 0,)) or "").strip():
            for _k, st in steps.iter_steps(p):
                if (st.get("type") == "install" and st.get("source") == "file") or st.get("type") == "filecopy":
                    raise HTTPException(403, "Dateien aus dem Repository: für Ihren Mandanten ist kein Repository-Ordner eingerichtet "
                                             "(bitte einen Hauptadmin fragen). winget, Befehle und Skripte gehen ohne.")
    p["steps"] = json.dumps(p["steps"], ensure_ascii=False)
    p["conditions"] = json.dumps(p["conditions"], ensure_ascii=False)
    return p


def _script_sig(st):
    """Custom code in a step - (type, text) or None."""
    t = st.get("type")
    if t == "command":
        return ("command", (st.get("command") or "").strip())
    if t == "powershell":
        return ("powershell", (st.get("script") or "").strip())
    if t == "uninstall" and (st.get("command") or "").strip():
        return ("uninstall", st["command"].strip())
    return None


# Hint (NOT a security boundary - can be rewritten): accesses to shares or downloads in tenant scripts
NET_HINT_RX = re.compile(r"(\\\\[A-Za-z0-9_.$-]+\\|\bnet(?:\.exe)?\s+use\b|New-PSDrive|Invoke-WebRequest|\biwr\b|"
                         r"Invoke-RestMethod|\birm\b|Start-BitsTransfer|bitsadmin|Net\.WebClient|DownloadFile|DownloadString|"
                         r"\bcurl(?:\.exe)?\b|\bwget\b|certutil[^\n]*-urlcache|https?://)", re.I)


def net_hints(p):
    """Places in scripts of a tenant package that access shares or the internet - as a hint only."""
    out = []
    for _k, st in steps.iter_steps(steps.normalize(p)):
        sig = _script_sig(st)
        texts = [sig[1]] if sig else []
        if st.get("type") == "install" and st.get("source") == "file":
            texts.append(st.get("arguments") or "")
        for t in texts:
            m = NET_HINT_RX.search(t or "")
            if m:
                out.append(f"{steps.step_title(st)}: „{m.group(0)[:60]}“")
                break
    return out


def _pkg_out(r, stats=None, names=None):
    p = steps.normalize(deploy.row_to_package(r))
    p.update({k: r.get(k) for k in ("created_at", "updated_at")})
    all_steps = [s for _k, s in steps.iter_steps(p)]
    p["step_count"] = len(all_steps)
    p["step_types"] = sorted({s["type"] for s in all_steps})
    p["conditions_text"] = steps.describe_conditions(steps.clean_conditions(p["conditions"]))
    p["run_as_label"] = steps.pkg_run_as_label(p["run_as"])
    p["tenant_name"] = (names or {}).get(p.get("tenant_id"))
    p["ou_edit"] = 1 if r.get("ou_edit") else 0  # 2.30: OU admins of the tenant may change
    p["integrity_check"] = 1 if r.get("integrity_check") else 0  # 2.64.0: break check switched on
    try:
        p["integrity"] = json.loads(r.get("integrity") or "null")
    except ValueError:
        p["integrity"] = None
    p["notify_mode"], p["notify_effective"], p["notify_default"] = _notify_state(p, all_steps)
    if p.get("type") == "winget" and p.get("winget_id"):
        pk = winget.package(p["winget_id"])
        p["latest"] = pk["latest"] if pk else None
        p["catalog_name"] = pk["name"] if pk else None
        st = (stats or {}).get(p["winget_id"].lower()) or {}
        p["installs"] = st.get("installs", 0)
        p["outdated_installs"] = st.get("outdated", 0)
        # Without a fixed version the latest is always installed - the displayed version follows the catalog
        p["effective_version"] = p.get("winget_version") or p["latest"]
    return p


@app.get("/api/packages")
def api_packages(user=U):
    # 2.66.0: packages from the winget cache are in the list too (badge "winget-Cache") - switch the cache on for a program
    # and it is there to deploy by hand, from the repository in the LAN (2.35.2 hid them as background plumbing)
    # 2.66.1: never twice - if an own package installs the program, its cache package stays in the background
    hide = deploy.covered_cache_packages()
    rows = [r for r in db.q("SELECT * FROM packages ORDER BY name COLLATE NOCASE") if r["id"] not in hide and access.can_see_package(user, r)]
    ws, ps = access.sql_in(user, "computer_id")  # OU admin: installation counts of only their computers
    stats = {r["wid"]: r for r in db.q(f"""SELECT lower(winget_id) wid, COUNT(DISTINCT computer_id) installs,
                                          COUNT(DISTINCT CASE WHEN outdated=1 THEN computer_id END) outdated
                                          FROM software WHERE winget_id IS NOT NULL AND {ws} GROUP BY lower(winget_id)""", ps)}
    names = {t["id"]: t["name"] for t in db.q("SELECT id, name FROM tenants")}
    out = [_pkg_out(r, stats, names) for r in rows]
    pref = _ou_prefixes(user)
    for p in out:
        p["editable"] = access.can_edit_package(user, p)
        p["integrity"] = integrity.scope_view(p.get("integrity"), pref)
    return out


@app.get("/api/packages/meta")
def api_packages_meta(user=U):
    covered = deploy.covered_cache_packages()  # 2.66.1
    return {"os": steps.OS_KEYS, "arch": steps.ARCH_KEYS, "logon": steps.LOGON, "ps_versions": steps.PS_VERSIONS,
            "file_modes": steps.FILE_MODES, "reg_modes": steps.REG_MODES, "run_as": steps.RUN_AS,
            "step_run_as": steps.STEP_RUN_AS, "winget_run_as": steps.WINGET_RUN_AS, "pkg_run_as": db.setting("pkg_run_as"), "step_types": steps.STEP_TYPES, "phases": steps.PHASES,
            "default_conditions": steps.default_conditions(), "service_login": config.service_login() if not access.scoped(user) else "verborgen",
            "tenants": ([{"id": t["id"], "name": t["name"], "repo_folder": t["repo_folder"]} for t in access.build_tenants(user)]
                        if access.scoped(user) else db.q("SELECT id, name, repo_folder FROM tenants ORDER BY name COLLATE NOCASE")),
            "profiles": [{"id": p["id"], "name": p["name"], "is_default": p["is_default"]} for p in profiles.all_profiles()],
            "collections": _collection_choices(user),
            # 2.35.5: cache packages with a marker - selection lists do not offer them but show one that is already selected
            "packages": [{"id": r["id"], "name": r["name"], "version": r["version"], "cache": bool(r["cache"]), "covered": r["id"] in covered} for r in db.q(
                "SELECT id, name, version, tenant_id, id IN (SELECT package_id FROM winget_cache WHERE package_id IS NOT NULL) cache "
                "FROM packages ORDER BY name COLLATE NOCASE")
                         if access.can_see_package(user, r)]}


@app.get("/api/packages/{pid}")
def api_package(pid: int, user=U):
    r = access.need_package(user, pid)
    out = _pkg_out(r)
    out["editable"] = access.can_edit_package(user, r)
    out["integrity"] = integrity.scope_view(out.get("integrity"), _ou_prefixes(user))
    if not access.scoped(user):  # 2.41.1: winget IDs whose updates run with this package (main admins only)
        out["update_for"] = [x["winget_id"] for x in db.q(
            "SELECT winget_id FROM winget_update_packages WHERE package_id=? ORDER BY winget_id COLLATE NOCASE", (pid,))]
    return out


def _sync_update_for(pid, data, user):
    """2.41.1: "Für Updates verwenden" in the package editor - same table as in the software details, so both places
    always show the same. A winget ID listed here moves from another package to this one."""
    if "update_for" not in data or access.scoped(user):
        return
    raw = data.get("update_for") or []
    if not isinstance(raw, list):
        _err("Für Updates verwenden: Liste von winget-IDs erwartet.")
    want: dict[str, str] = {}
    for w in raw:
        w = str(w or "").strip()
        if not util.WINGET_ID_RE.match(w):
            _err(f"Für Updates verwenden: ungültige winget-ID „{w[:80]}“.")
        want.setdefault(w.lower(), w)
    if want and db.val("SELECT tenant_id FROM packages WHERE id=?", (pid,)) is not None:
        _err("Pakete eines Mandanten können nicht für Updates aller Computer verwendet werden.")
    have = {r["winget_id"].lower(): r["winget_id"] for r in db.q("SELECT winget_id FROM winget_update_packages WHERE package_id=?", (pid,))}
    name = db.val("SELECT name FROM packages WHERE id=?", (pid,))
    for k, w in have.items():
        if k not in want:
            db.ex("DELETE FROM winget_update_packages WHERE winget_id=? AND package_id=?", (w, pid))
            pklog.info("winget", f"Updates für {w}: wieder Standard (winget upgrade bzw. winget-Cache).", user=user["username"])
    for k, w in want.items():
        if k in have:
            continue
        db.ex("""INSERT INTO winget_update_packages(winget_id, package_id, set_by, set_at) VALUES(?,?,?,?)
                 ON CONFLICT(winget_id) DO UPDATE SET winget_id=excluded.winget_id, package_id=excluded.package_id,
                 set_by=excluded.set_by, set_at=excluded.set_at""", (w, pid, user["username"], util.now()))
        pklog.info("winget", f"Updates für {w}: mit Paket „{name}“ statt winget upgrade.", user=user["username"])


@app.post("/api/packages/{pid}/integrity/check")
def api_package_integrity_check(pid: int, user=U):
    """Check the repository files of the package directly on the share now (with fingerprint if the date changed)."""
    access.need_package(user, pid)
    if not integrity.throttle_check(user["username"], pid):
        raise HTTPException(429, "Gerade eben geprüft – bitte einige Sekunden warten.")
    res = integrity.check_package(pid, live=True, who=user["username"])
    return integrity.scope_view(res, _ou_prefixes(user))


def _notify_state(p, all_steps=None):
    """Windows notification on the client: same rule as toast.classify -> (mode, effective, what "" would give)."""
    from . import toast
    mode = p.get("notify_user") or ""
    if all_steps is None:
        all_steps = [s for _k, s in steps.iter_steps(steps.normalize(p))]
    installs = any(toast._real_install(s, mode) for s in all_steps if s.get("type") != "nested")
    uninstall = bool(re.match(r"^(Deinstallation|Uninstall)\b", p.get("name") or "", re.I))
    default = bool(db.setting("toast_enabled")) and installs and not uninstall
    return mode, mode == "on" or (mode == "" and default), default


@app.post("/api/packages/{pid}/notify")
def api_package_notify(pid: int, data: dict = Body(...), user=U):
    """2.65.0: switch in the package list / winget cache - Windows notification on the client on or off.
    If the wanted state is what the settings give anyway, the package goes back to "wie in den Einstellungen"."""
    r = access.need_package(user, pid)
    if not access.can_edit_package(user, r):
        raise HTTPException(403, "Nur wer das Paket ändern darf, kann die Benachrichtigung ein- oder ausschalten.")
    on = bool(data.get("on"))
    p = deploy.row_to_package(r)
    _m, _eff, default = _notify_state({**p, "notify_user": ""})
    mode = "" if on == default else ("on" if on else "off")
    db.ex("UPDATE packages SET notify_user=? WHERE id=?", (mode, pid))
    if on:
        pklog.info("deploy", f"Paket „{r['name']}“: Benachrichtigung am Client eingeschaltet.", user=user["username"])
    else:
        pklog.info("deploy", f"Paket „{r['name']}“: Benachrichtigung am Client ausgeschaltet.", user=user["username"])
    mode2, eff, default = _notify_state({**p, "notify_user": mode})
    return {"notify_mode": mode2, "notify_effective": eff, "notify_default": default}


@app.post("/api/packages/{pid}/integrity/enable")
def api_package_integrity_enable(pid: int, data: dict = Body(...), user=U):
    """2.64.0: switch the break check of a package on/off. On: the current content counts as the confirmed state."""
    r = access.need_package(user, pid)
    if not access.can_edit_package(user, r):
        raise HTTPException(403, "Nur wer das Paket ändern darf, kann die Bruchprüfung ein- oder ausschalten.")
    on = bool(data.get("on"))
    db.ex("UPDATE packages SET integrity_check=? WHERE id=?", (1 if on else 0, pid))
    if on:
        try:
            integrity.accept(deploy.row_to_package(r), user["username"], _ou_prefixes(user), pid=pid)
        except (remote.RemoteError, OSError) as e:
            db.ex("UPDATE packages SET integrity_check=0 WHERE id=?", (pid,))
            _err(_repo_err(user, e))
    res = integrity.check_package(pid, live=True, who=user["username"])
    if on:
        pklog.info("deploy", f"Paket „{r['name']}“: Bruchprüfung eingeschaltet.", user=user["username"])
    else:
        pklog.info("deploy", f"Paket „{r['name']}“: Bruchprüfung ausgeschaltet.", user=user["username"])
    return {"on": on, "integrity": integrity.scope_view(res, _ou_prefixes(user))}


@app.post("/api/packages/{pid}/integrity/accept")
def api_package_integrity_accept(pid: int, user=U):
    """\"Neuen Stand übernehmen\": the current content of the repository files counts as confirmed (deliberate change).
    OU admins: only files in their tenant folders (central files are confirmed by a main admin only)."""
    r = access.need_package(user, pid)
    if not access.can_edit_package(user, r):
        raise HTTPException(403, "Nur wer das Paket ändern darf, kann den neuen Stand übernehmen.")
    try:
        out = integrity.accept(deploy.row_to_package(r), user["username"], _ou_prefixes(user), pid=pid)
    except (remote.RemoteError, OSError) as e:
        _err(_repo_err(user, e))
    res = integrity.check_package(pid, live=True, who=user["username"])
    pklog.info("deploy", f"Paket „{r['name']}“: neuer Stand der Repository-Dateien übernommen ({out['count']} Datei(en)).",
               user=user["username"])
    msi = out.get("msi")
    if msi and msi.get("version") and (r.get("version") or "").strip() != msi["version"]:
        out["version_hint"] = msi["version"]
    out["integrity"] = integrity.scope_view(res, _ou_prefixes(user))
    return out


@app.post("/api/packages")
def api_package_create(data: dict = Body(...), user=U):
    if access.scoped(user):
        data = {**data, "tenant_id": access.own_tenant_for(user, data.get("tenant_id"))}
    p = _pkg_values(data, user=user)
    if data.get("update_for") and p.get("tenant_id") is not None and not access.scoped(user):
        _err("Pakete eines Mandanten können nicht für Updates aller Computer verwendet werden.")
    ids, pending = _dup_guard(p, None, user, data)
    cols = deploy.PKG_FIELDS + ["created_at", "updated_at"]
    pid = db.ex(f"INSERT INTO packages({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                tuple(p[k] for k in deploy.PKG_FIELDS) + (util.now(), util.now()))
    db.ex("UPDATE packages SET ou_edit=? WHERE id=?", (_ou_edit_flag(user, data), pid))
    repofiles.store_idents(pid, ids, pending)
    pklog.info("deploy", f"Paket '{p['name']}' angelegt.", user=user["username"])
    _sync_update_for(pid, data, user)
    integrity.after_save(pid)  # record the state of the repository files
    return {"id": pid, "warnings": _net_warn(p, user)}


@app.put("/api/packages/{pid}")
def api_package_update(pid: int, data: dict = Body(...), user=U):
    if not db.val("SELECT 1 FROM packages WHERE id=?", (pid,)):
        raise HTTPException(404)
    if access.scoped(user):
        data = {**data, "tenant_id": access.own_tenant_for(user, data.get("tenant_id"))}
    p = _pkg_values(data, pid, user=user)
    if data.get("update_for") and p.get("tenant_id") is not None and not access.scoped(user):
        _err("Pakete eines Mandanten können nicht für Updates aller Computer verwendet werden.")
    ids, pending = _dup_guard(p, pid, user, data)
    db.ex(f"UPDATE packages SET {', '.join(k + '=?' for k in deploy.PKG_FIELDS)}, updated_at=? WHERE id=?",
          tuple(p[k] for k in deploy.PKG_FIELDS) + (util.now(), pid))
    db.ex("UPDATE packages SET ou_edit=? WHERE id=?",
          (_ou_edit_flag(user, data, db.q1("SELECT ou_edit FROM packages WHERE id=?", (pid,))), pid))
    repofiles.store_idents(pid, ids, pending)
    pklog.info("deploy", f"Paket '{p['name']}' geändert.", user=user["username"])
    _sync_update_for(pid, data, user)
    integrity.after_save(pid)  # record new files - changed ones stay a break until someone confirms
    return {"ok": True, "warnings": _net_warn(p, user)}


def _ou_edit_flag(user, data, old=None):
    """2.30: May an OU admin change the package/schedule? Self-created: yes. From the main admin: only with the checkbox
    "OU-Admins dürfen ändern" (default: no - otherwise a tenant changes what the main admin built for them)."""
    if access.scoped(user):
        return 1
    if "ou_edit" in data:
        return 1 if data.get("ou_edit") else 0
    return 1 if (old or {}).get("ou_edit") else 0


def _net_warn(p, user):
    """2.29.1: Tenant package with access to shares/internet in the script -> hint to the UI and the log."""
    if not p.get("tenant_id"):
        return []
    try:
        hits = net_hints({"steps": json.loads(p["steps"]) if isinstance(p["steps"], str) else p["steps"]})
    except Exception:  # noqa: BLE001 - a hint must never prevent saving
        return []
    if hits:
        found = "; ".join(hits[:5])
        pklog.warn("deploy", f"Paket '{p['name']}' (Mandant) greift im Skript auf Freigaben oder das Internet zu: {found}",
                   user=user["username"])
        return [f"Zugriff auf Freigaben/Internet im Skript: {x}" for x in hits[:10]]
    return []


def _dup_guard(p, pid, user, data):
    """Duplicate lock (2.27): the same software (winget ID, MSI product code, SHA-256 of the installation file) in
    another scope - central or another tenant - is rejected; main admins may override."""
    try:
        return repofiles.guard_package(p, pid, user, allow=bool(data.get("allow_duplicate")))
    except repofiles.RepoError as e:
        _rerr(user, e)


@app.post("/api/packages/export")
def api_packages_export(data: dict = Body(...), user=U):
    """Packages as a file (*.pkpackages.json) - the browser saves it. Nested packages are taken along."""
    out, warnings, extra = pkgexport.export(user, data.get("ids") or [])
    pklog.info("deploy", f"{len(out['packages'])} Paket(e) exportiert.", user=user["username"])
    return {"filename": pkgexport.filename(), "data": out, "warnings": warnings, "extra": extra}


@app.get("/api/recent")
def api_recent(user=U):
    """2.60.0: the last computers this user opened (tabs at the top)."""
    return recent.listing(user)


@app.post("/api/recent/{cid}")
def api_recent_touch(cid: int, user=U):
    return recent.touch(user, cid)


@app.delete("/api/recent/{cid}")
def api_recent_close(cid: int, user=U):
    return recent.close(user, cid)


@app.delete("/api/recent")
def api_recent_clear(user=U):
    return recent.close(user)


def _label_printers_for(user):
    """OU admins: printers on computers of their area (no foreign computer names) and - 2.67.2 (audit 2026-12) - only the
    network printers assigned to one of their tenants (before: every network printer, across tenants)."""
    allowed = access.computer_ids(user)
    if allowed is None:
        return labelprint.listing()
    mine = set(access.tenant_ids(user) or [])
    return [p for p in labelprint.listing()
            if (p["kind"] == "net" and mine & set(labelprint.tenants_of(p))) or (p["kind"] != "net" and p["computer_id"] in allowed)]


def _label_size():
    return labels.parse_size(db.setting("label_size"))


def _here(user, request):
    """2.62.0: computers the browser probably runs on (address, name, last logged-on user) - like the kiosk, without a
    live check. Only for suggesting the label printer; nothing is run on them."""
    try:
        return [c["id"] for c in kiosk.candidates(user["username"], _ip(request))]
    except Exception:
        return []


@app.get("/api/labels/defaults")
def api_labels_defaults(request: Request, user=U):
    """2.58.1: the central footer for the print dialog (also for OU admins - it is not a secret).
    2.62.0: label size and the label printers; "suggested" = the printer on the computer the browser runs on."""
    w, h = _label_size()
    printers = [{"id": p["id"], "name": p["name"], "lang": p["lang"], "lang_label": p["lang_label"], "kind": p["kind"],
                 "computer_id": p["computer_id"], "problem": labelprint.check_size(p["lang"], w, h, p.get("printer_name") or "")}
                for p in _label_printers_for(user)]
    here = [p for p in labelprint.for_computers(_here(user, request)) if any(x["id"] == p["id"] for x in printers)]
    ok = [p for p in here if not labelprint.check_size(p["lang"], w, h, p.get("printer_name") or "")]
    return {"footer": labels.clean_footer(db.setting("label_footer")), "size": {"w": w, "h": h, "label": labels.size_label(db.setting("label_size"))},
            "printers": printers, "suggested": ok[0]["id"] if ok else None}


def _label_items(user, data):
    ids = access.check_ids(user, data.get("ids"))  # OU admin: only own computers
    if not ids:
        _err("Bitte Computer auswählen.")
    barcode = "serial"  # 2.58.2: fixed - computer name and serial number as text, barcode with the serial number
    # without "footer" in the request: the central footer from the settings
    footer = labels.clean_footer(data["footer"] if "footer" in data else db.setting("label_footer"))
    try:
        copies = max(1, min(labels.MAX_COPIES, int(data.get("copies") or 1)))
    except (TypeError, ValueError):
        copies = 1
    if len(ids) * copies > labels.MAX_LABELS:
        _err(f"Höchstens {labels.MAX_LABELS} Etiketten auf einmal.")
    rows = {r["id"]: r for r in db.q(f"SELECT id, name, serial, manufacturer, model FROM computers WHERE id IN ({','.join('?' * len(ids))})",
                                     tuple(ids))}
    order = sorted((rows[i] for i in ids if i in rows), key=lambda r: str(r["name"] or "").lower())
    items = [labels.label_for(r, barcode, footer) for r in order for _ in range(copies)]
    if not items:
        _err("Keine Computer gefunden.")
    return order, items


@app.post("/api/labels")
def api_labels(data: dict = Body(...), user=U):
    """2.58.0: labels with computer name and serial number as PDF - one page per label (2.62.0: size from the settings)."""
    order, items = _label_items(user, data)
    w, h = _label_size()
    pklog.info("system", f"Etiketten gedruckt: {len(items)} für {len(order)} Computer.", user=user["username"])
    return Response(labels.build_pdf(items, "Etiketten", w, h), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="etiketten-{util.now()[:10]}.pdf"', "Cache-Control": "no-store"})


@app.post("/api/labels/print")
def api_labels_print(data: dict = Body(...), user=U):
    """2.62.0: labels directly on a label printer (no print dialog) - the printer chosen in the dialog, nothing else."""
    try:
        pid = int(data.get("printer_id") or 0)
    except (TypeError, ValueError):
        pid = 0
    printer = next((p for p in _label_printers_for(user) if p["id"] == pid), None)
    if printer is None:
        raise HTTPException(400, "Etikettendrucker nicht gefunden.")
    order, items = _label_items(user, data)
    w, h = _label_size()
    try:
        n = labelprint.print_labels(printer, items, w, h, user["username"])
    except labelprint.PrintError as e:
        _err(str(e))
    pklog.info("system", f"Etiketten gedruckt: {n} für {len(order)} Computer auf „{printer['name']}“.", user=user["username"])
    return {"count": n, "printer": printer["name"]}


@app.get("/api/label-printers")
def api_label_printers(user=U):
    """2.62.0: label printers and sizes for the settings (main admins)."""
    w, h = _label_size()
    return {"printers": [{**p, "tenant_ids": labelprint.tenants_of(p), "problem": labelprint.check_size(p["lang"], w, h, p.get("printer_name") or "")}
                         for p in labelprint.listing()],
            "tenants": [{"id": r["id"], "name": r["name"]} for r in db.q("SELECT id, name FROM tenants ORDER BY lower(name)")],
            "langs": labelprint.LANGS, "kinds": labelprint.KINDS, "dpis": labelprint.DPIS,
            "sizes": [{"key": k, "label": v[2]} for k, v in labels.SIZES.items()]}


@app.get("/api/label-printers/candidates")
def api_label_printer_candidates(q: str = "", user=U):
    """Printers from the scans of the computers - to choose the label printer from."""
    return labelprint.local_printers(q)


@app.get("/api/label-printers/size-check")
def api_label_size_check(size: str = "", user=U):
    try:
        key = labels.clean_size(size)
    except ValueError as e:
        return {"ok": False, "hint": str(e)}
    w, h = labels.parse_size(key)
    return {"ok": True, "hint": labels.size_check(w, h), "label": labels.size_label(key)}


def _label_printer_save(data, pid=None):
    try:
        v = labelprint.clean(data)
    except ValueError as e:
        _err(str(e))
    cols = ("name", "lang", "kind", "computer_id", "printer_name", "host", "port", "dpi", "tenant_ids")
    if pid:
        db.ex(f"UPDATE label_printers SET {', '.join(c + '=?' for c in cols)}, last_error=NULL WHERE id=?",
              tuple(v[c] for c in cols) + (pid,))
        return pid
    return db.ex(f"INSERT INTO label_printers({', '.join(cols)}, created_at) VALUES({', '.join('?' * len(cols))}, ?)",
                 tuple(v[c] for c in cols) + (util.now(),))


@app.post("/api/label-printers")
def api_label_printer_add(data: dict = Body(...), user=U):
    pid = _label_printer_save(data)
    pklog.info("system", f"Etikettendrucker angelegt: {db.val('SELECT name FROM label_printers WHERE id=?', (pid,), '')}.", user=user["username"])
    return {"id": pid}


@app.put("/api/label-printers/{pid}")
def api_label_printer_edit(pid: int, data: dict = Body(...), user=U):
    if not db.q1("SELECT id FROM label_printers WHERE id=?", (pid,)):
        raise HTTPException(404, "Etikettendrucker nicht gefunden.")
    _label_printer_save(data, pid)
    pklog.info("system", f"Etikettendrucker geändert: {db.val('SELECT name FROM label_printers WHERE id=?', (pid,), '')}.", user=user["username"])
    return {"id": pid}


@app.delete("/api/label-printers/{pid}")
def api_label_printer_delete(pid: int, user=U):
    name = db.val("SELECT name FROM label_printers WHERE id=?", (pid,), None)
    if name is None:
        raise HTTPException(404, "Etikettendrucker nicht gefunden.")
    db.ex("DELETE FROM label_printers WHERE id=?", (pid,))
    pklog.info("system", f"Etikettendrucker gelöscht: {name}.", user=user["username"])
    return {"ok": True}


@app.post("/api/label-printers/{pid}/test")
def api_label_printer_test(pid: int, user=U):
    """One test label (example content) on this printer."""
    printer = next((p for p in labelprint.listing() if p["id"] == pid), None)
    if printer is None:
        raise HTTPException(404, "Etikettendrucker nicht gefunden.")
    w, h = _label_size()
    lab = labels.Label("Testetikett", "TEST-0001", "POCKET KNIFE", "TEST-0001", labels.clean_footer(db.setting("label_footer")))
    try:
        labelprint.print_labels(printer, [lab], w, h, user["username"])
    except labelprint.PrintError as e:
        _err(str(e))
    pklog.info("system", f"Testetikett auf „{printer['name']}“ gedruckt.", user=user["username"])
    return {"ok": True}


@app.post("/api/config/export")
def api_config_export(data: dict = Body(...), user=U):
    """2.57.0: tools, custom scanners, scan profiles and collections as a file (*.pkconfig.json) - main admins only."""
    out, warnings, extra = cfgexport.export(data)
    n = sum(len(out[k]) for k in cfgexport.KINDS)
    pklog.info("system", f"Konfiguration exportiert ({n} Einträge).", user=user["username"])
    return {"filename": cfgexport.filename(out), "data": out, "warnings": warnings, "extra": extra}


@app.post("/api/config/import")
def api_config_import(data: dict = Body(...), user=U):
    """Check (dry_run, default) or import a *.pkconfig.json file. Missing references are listed before the import."""
    dry = data.get("dry_run", True) is not False
    res = cfgexport.run_import(user, data.get("data"), data.get("conflict") or "skip", data.get("parent_id"), dry_run=dry)
    if not dry:
        c = res["count"]
        pklog.info("system", f"Konfigurations-Import: {c['new'] + c['copy']} angelegt, {c['skip']} übersprungen, "
                             f"{c['error']} mit Fehler, {res['missing']} fehlende(r) Verweis(e).", user=user["username"])
    return res


@app.post("/api/packages/import")
def api_packages_import(data: dict = Body(...), user=U):
    """Check a package file (dry_run, default) or import it. The same rules as when saving in the editor."""
    dry = data.get("dry_run", True) is not False
    res = pkgexport.run_import(user, data.get("data"), data.get("tenant_id"), data.get("conflict") or "skip",
                               dry_run=dry, pkg_values=_pkg_values, allow_dup=bool(data.get("allow_duplicate")))
    if not dry:
        for x in res["items"]:
            if x.get("id"):
                integrity.after_save(x["id"])
        # Fingerprints/MSI codes were not read from the share inside the transaction - add them now
        import threading as _th
        _th.Thread(target=repofiles.backfill, name="pk-idents", daemon=True).start()
        c = res["count"]
        pklog.info("deploy", f"Paket-Import: {c['new'] + c['copy']} angelegt, {c['skip']} übersprungen, {c['error']} mit Fehler.",
                   user=user["username"])
    return res


@app.post("/api/packages/{pid}/duplicate")
def api_package_duplicate(pid: int, user=U):
    r = access.need_package(user, pid)
    cols = deploy.PKG_FIELDS + ["created_at", "updated_at"]
    vals = [r[k] for k in deploy.PKG_FIELDS]
    vals[deploy.PKG_FIELDS.index("name")] = r["name"] + " (Kopie)"
    if access.scoped(user):
        # OU admin: the copy belongs to their tenant (e.g. a central package as a template) - files only from its folder
        tid = access.own_tenant_for(user, r.get("tenant_id") if r.get("tenant_id") in
                                    [t["id"] for t in access.build_tenants(user)] else None)
        data = {**deploy.row_to_package(r), "tenant_id": tid, "name": r["name"] + " (Kopie)"}
        p = _pkg_values(data, user=user)
        vals = [p[k] for k in deploy.PKG_FIELDS]
    ids, pending = _dup_guard(dict(zip(deploy.PKG_FIELDS, vals)), None, user, {})
    nid = db.ex(f"INSERT INTO packages({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})", tuple(vals) + (util.now(), util.now()))
    db.ex("UPDATE packages SET ou_edit=? WHERE id=?", (_ou_edit_flag(user, {}, r), nid))
    repofiles.store_idents(nid, ids, pending)
    integrity.after_save(nid)
    return {"id": nid}


@app.post("/api/packages/merge")
def api_packages_merge(data: dict = Body(...), user=U):
    """2.32: Combine several packages into a new one - nested (stays linked to the originals, whose conditions,
    "Ausführen als" and restart continue to apply) or as a copy of the steps (independent)."""
    ids = []
    if not isinstance(data.get("ids"), list):
        _err("Bitte Pakete auswählen.")
    for x in data["ids"]:
        try:
            x = int(x)
        except (TypeError, ValueError):
            _err("Ungültige Paket-ID.")
        if x not in ids:
            ids.append(x)
    if len(ids) < 2:
        _err("Mindestens zwei Pakete auswählen.")
    if len(ids) > 50:
        _err("Höchstens 50 Pakete auf einmal.")
    rows = [access.need_package(user, i) for i in ids]
    mode = "copy" if data.get("mode") == "copy" else "nested"
    tenants = {int(r["tenant_id"]) for r in rows if r.get("tenant_id")}
    if len(tenants) > 1:
        _err("Pakete verschiedener Mandanten lassen sich nicht zusammenfassen – zentrale Pakete gehen mit jedem Mandanten.")
    tid = next(iter(tenants), None)
    if access.scoped(user):
        tid = access.own_tenant_for(user, tid if tid in [t["id"] for t in access.build_tenants(user)] else None)
    pkgs = [steps.normalize(deploy.row_to_package(r)) for r in rows]
    on_error = "continue" if data.get("continue_on_error") else "stop"
    nid = lambda: secrets.token_hex(4)  # noqa: E731
    if mode == "nested":
        main = [{"id": nid(), "type": "nested", "package_id": r["id"], "title": "", "enabled": True, "run_as": "inherit",
                 "on_error": on_error, "timeout_min": 0, "conditions": steps.default_conditions()} for r in rows]
        st = {"pre": [], "main": main, "post": []}
    else:
        st = {"pre": [], "main": [], "post": []}
        for r, p in zip(rows, pkgs):
            if steps.client_checks(steps.clean_conditions(p.get("conditions") or steps.default_conditions())) or \
                    (p.get("conditions") or {}).get("collections"):
                _err(f"Paket „{r['name']}“ hat eigene Bedingungen – die gingen beim Kopieren der Schritte verloren. "
                     "Bitte „verschachtelt“ wählen.")
            for ph in ("pre", "main", "post"):
                for s in p["steps"].get(ph) or []:
                    s = json.loads(json.dumps(s))
                    s["id"] = nid()
                    if s.get("run_as") in (None, "", "inherit") and p.get("run_as") and s.get("type") in (
                            "install", "command", "powershell", "filecopy", "registry", "uninstall"):
                        s["run_as"] = p["run_as"]  # run as in the original, even if the new package is configured differently
                    if ph == "main" and on_error == "continue":
                        s["on_error"] = "continue"
                    st[ph].append(s)
    name = str(data.get("name") or "").strip() or " + ".join(r["name"] for r in rows)[:200]
    new = {"name": name[:200], "version": "", "description": str(data.get("description") or "").strip()[:2000]
           or "Zusammengefasst aus: " + ", ".join(r["name"] for r in rows),
           "run_as": "default", "tenant_id": tid, "steps": st,
           "conditions": steps.default_conditions(),
           # as with schedules with several packages: the strongest restart setting applies to the whole package
           "reboot": deploy.strongest_reboot(p.get("reboot") for p in pkgs),
           "rescan": 1 if any(p.get("rescan") for p in pkgs) else 0,
           "timeout_min": max(int(p.get("timeout_min") or 0) for p in pkgs) or db.setting("deploy_timeout_minutes"),
           "notify_user": "", "rescan_profile_id": None,
           # 2.56.0: update lock - process names of all packages; "always install" only if every package says so
           "in_use_procs": ", ".join(list(dict.fromkeys(x.strip() for p in pkgs for x in str(p.get("in_use_procs") or "").split(",")
                                                        if x.strip()))[:inuse.MAX_PROCS]) or None,
           "in_use_ignore": 1 if pkgs and all(p.get("in_use_ignore") for p in pkgs) else 0,
           "in_use_stage": 0 if any(p.get("in_use_stage") == 0 for p in pkgs) else 1,
           "allow_duplicate": bool(data.get("allow_duplicate"))}  # 2.32.5: as when saving (main admins only)
    # Then scan: as with the individual packages - a common profile directly, different ones as "Scannen" steps at the end
    prof = []
    for p in pkgs:
        x = deploy.rescan_profiles({**p, "composite": False})
        if x and x[0] not in prof:
            prof.append(x[0])
    apps = profiles.apps_profile_id()
    new["rescan"] = 1 if prof else 0
    new["rescan_profile_id"] = prof[0] if len(prof) == 1 and prof[0] != apps else None
    if len(prof) > 1:
        for x in prof:
            if x != apps:
                st["post"].append({"id": nid(), "type": "scan", "profile_id": x, "title": "", "enabled": True, "run_as": "inherit",
                                   "on_error": "continue", "timeout_min": 0, "conditions": steps.default_conditions()})
    res = api_package_create(new, user=user)
    pklog.info("deploy", f"Paket '{name}' aus {len(rows)} Paketen zusammengefasst ({'verschachtelt' if mode == 'nested' else 'Kopie der Schritte'}).",
               user=user["username"])
    return res


@app.delete("/api/packages/{pid}")
def api_package_delete(pid: int, user=U):
    users = [r["name"] for r in db.q("SELECT id, name, steps FROM packages WHERE steps LIKE '%nested%'")
             if any(s.get("type") == "nested" and s.get("package_id") == pid
                    for _k, s in steps.iter_steps(steps.normalize(deploy.row_to_package(r))))]
    if users:
        _err("Das Paket wird als verschachteltes Paket verwendet in: " + ", ".join(users))
    used = [r["name"] for r in db.q("SELECT name, packages FROM schedules") if pid in json.loads(r["packages"] or "[]")]
    if used:
        _err("Das Paket wird in Zeitplänen verwendet: " + ", ".join(used))
    upd = [r["winget_id"] for r in db.q("SELECT winget_id FROM winget_update_packages WHERE package_id=?", (pid,))]
    if upd:
        _err("Das Paket wird für Updates verwendet: " + ", ".join(upd) + " – erst in der Software auf „Standard“ zurückstellen.")
    try:
        wingetcache.check_package_delete(pid)  # 2.35: is the cache folder still needed by a deployment?
    except wingetcache.CacheError as e:
        _err(e)
    db.ex("DELETE FROM packages WHERE id=?", (pid,))
    repofiles.forget_idents(pid)
    wingetcache.package_deleted(pid, user["username"])  # 2.35: package from the winget cache -> remove the folder and entry too
    return {"ok": True}


@app.post("/api/repository/test")
def api_repository_test(user=U):
    try:
        res = remote.test_repository()
    except Exception as e:
        _err(e)
    lvl = pklog.info if res["ok"] else pklog.warn
    lvl("system", "Repository-Test " + ("erfolgreich" if res["ok"] else "fehlgeschlagen") + ": "
        + "; ".join(f"{s['step']}: {s['detail']}" for s in res["steps"]), user=user["username"])
    return res


@app.post("/api/packages/preview")
def api_package_preview(data: dict = Body(...), user=U):
    """What a step actually executes on the client."""
    pkg = {"run_as": steps.pkg_run_as(data.get("run_as")), "version": data.get("version") or ""}
    try:
        st = steps.clean_step(data.get("step") or {})
    except ValueError as e:
        return {"command": "", "error": str(e), "notes": [], "run_as_label": ""}
    return steps.preview(st, pkg)


def _repo_scope(user, path):
    """OU admin: only within the repository folders of their tenants (with "eigene Pakete erlaubt"). Empty path ->
    the (first) own folder."""
    if not access.scoped(user):
        return path
    roots = [(t.get("repo_folder") or "").replace("/", "\\").strip("\\") for t in access.build_tenants(user)]
    roots = [r for r in roots if r]
    rel = (path or "").replace("/", "\\").strip("\\")
    if not rel:
        return roots[0] if roots else ""
    parts = [x for x in rel.split("\\") if x not in ("", ".")]
    if ".." in parts:
        raise HTTPException(403, "Ungültiger Pfad.")
    norm = "\\".join(parts).lower()
    if not any(norm == r.lower() or norm.startswith(r.lower() + "\\") for r in roots):
        raise HTTPException(403, "Nur der Repository-Ordner Ihres Mandanten ist freigegeben.")
    return "\\".join(parts)


@app.get("/api/repository/msi")
def api_repository_msi(path: str, user=U):
    """Read MSI properties (ProductName, Version, manufacturer, product code, platform) from the repository."""
    from . import msi
    path = _repo_scope(user, path)
    if not path.lower().endswith((".msi", ".msp")):
        _err("Keine MSI-Datei")
    try:
        with remote.repo_open_rel(path) as fh:
            return msi.read(fh)
    except msi.MsiError as e:
        _err(e)
    except Exception as e:
        _err(f"MSI konnte nicht gelesen werden: {e}")


@app.get("/api/repository/search")
def api_repository_search(q: str = "", path: str = "", refresh: int = 0, user=U):
    """Search the repository for file or folder names (from path, all subfolders). OU admins without a path: in all
    repository folders of their tenants. The search runs on the in-memory index (remote.repo_search);
    refresh=1 re-reads it (main admins only - the re-read affects the whole repository)."""
    if access.scoped(user) and not (path or "").strip():
        roots = [(t.get("repo_folder") or "").strip() for t in access.build_tenants(user) if (t.get("repo_folder") or "").strip()]
    else:
        roots = [path]
    out = {"items": [], "truncated": False, "cached": True, "age": 0}
    fresh = bool(refresh) and not access.scoped(user)
    limit = 200
    try:
        for i, r in enumerate(roots):
            res = remote.repo_search(_repo_scope(user, r), q, limit=limit, refresh=fresh and i == 0)
            out["items"] += res["items"]
            out["truncated"] = out["truncated"] or res["truncated"]
            out["cached"] = out["cached"] and bool(res.get("cached"))
            out["age"] = max(out["age"], int(res.get("age") or 0))
    except Exception as e:
        _err(_repo_err(user, e))
    # Several tenant folders (OU admin): sort together, remove duplicates, one limit for all
    seen, items = set(), []
    for it in sorted(out["items"], key=lambda x: (not x["dir"], (x["folder"] + "\\" + x["name"]).lower())):
        k = (it["folder"].lower(), it["name"].lower())
        if k not in seen:
            seen.add(k)
            items.append(it)
    if len(items) > limit:
        items, out["truncated"] = items[:limit], True
    out["items"] = items
    if not out["cached"]:
        out["age"] = None
    out["index"] = remote.repo_cache_status(full=not access.scoped(user))
    return out


def _repo_err(user, e):
    """Error message of the repository - for OU admins without path, server and account of the share."""
    msg = str(e)
    if not access.scoped(user):
        return msg
    root = str(db.setting("repo_path") or "").strip()
    secrets = []
    if root:
        for v in (root, root.replace("/", "\\"), root.replace("\\", "/")):
            secrets += [v, v.rstrip("\\/")]
        try:
            secrets.append(remote._repo_server(root))
        except Exception:
            pass
    try:
        login = config.repo_login() or ""
        if login:
            secrets += [login, login.split("\\")[-1].split("@")[0]]
    except Exception:
        pass
    for v in sorted({x for x in secrets if x and len(x) >= 3}, key=len, reverse=True):
        msg = re.sub(re.escape(v), "…", msg, flags=re.I)
    return msg


@app.get("/api/repository")
def api_repository(path: str = "", used: int = 0, user=U):
    path = _repo_scope(user, path)
    try:
        out = {"path": path, "root": "" if access.scoped(user) else db.setting("repo_path"), "items": remote.repo_list(path)}
    except Exception as e:
        _err(_repo_err(user, e))
    if used:
        # Repository view (2.27): which entries are used by packages
        u = repofiles.used_map(path)
        for it in out["items"]:
            it["used_by"] = u.get(it["name"].lower()) or []
    return out


@app.get("/api/repository/info")
def api_repository_info(path: str = "", user=U):
    """Limits for the upload and hints for the repository view."""
    scoped = access.scoped(user)
    roots = repofiles.roots(user)
    out = {"max_mb": db.setting("repo_upload_max_mb"), "chunk": repofiles.CHUNK, "scoped": bool(scoped),
           "types": ",".join(repofiles.upload_types()) if scoped else "", "roots": roots, "tenants": [],
           "text_types": repoedit.text_types()}
    if scoped:
        for t in access.build_tenants(user):
            f = repofiles.norm(t.get("repo_folder"))
            if not f:
                continue
            q = repofiles.quota_bytes(t["id"])
            used = None
            try:
                used = repofiles.used_bytes(f) if q else None
            except Exception:
                pass
            out["tenants"].append({"name": t["name"], "folder": f, "quota_mb": q // 1048576 if q else 0,
                                   "used_mb": round(used / 1048576, 1) if used is not None else None})
    else:
        out["repo_path"] = db.setting("repo_path")
    return out


@app.get("/api/repository/usage")
def api_repository_usage(path: str, user=U):
    path = _repo_scope(user, path)
    hits = repofiles.usage(path)
    return {"path": path, "used_by": sorted({repofiles._owner_text(h[4]) for h in hits})}


def _repo_call(user, fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except (repofiles.RepoError, remote.RemoteError, OSError) as e:
        _rerr(user, e)
    except Exception as e:  # smbprotocol errors are not OSError
        if type(e).__module__.startswith(("smbprotocol", "smbclient")):
            _rerr(user, remote.RemoteError(f"Repository: {e}"))
        raise


# 2.52.0: hints for own PowerShell code - what script block logging would write as a warning (event 4104); only hints
@app.get("/api/pslint/overview")
def api_pslint_overview(user=U):
    """2.56.1: own PowerShell code with hints (scanners, tools, package steps) - packages only of the user's area;
    scanners and tools only for main administrators (like their editors)."""
    from . import pslint
    main_admin = not access.scoped(user)
    rows = pslint.overview(package_ok=lambda row: access.can_see_package(user, row))
    return {"rows": [r for r in rows if r["kind"] == "package" or main_admin]}


@app.get("/api/marks")
def api_marks(user=U):
    """2.57.0: the yellow "!" - {scanner|tool|profile|collection|package: {id: [reasons]}}. OU admins only packages and
    collections of their area (scanners, tools and profiles are edited only by main administrators)."""
    if not access.scoped(user):
        return health.marks()
    vis = _visible_collections(user) or set()
    pk = {r["id"]: r for r in db.q("SELECT id, tenant_id FROM packages")}
    return health.marks(main_admin=False, package_ok=lambda pid: pid in pk and access.can_see_package(user, pk[pid]),
                        collection_ok=lambda cid: cid in vis)


@app.post("/api/pslint")
def api_pslint(data: dict = Body(...), user=U):
    from . import pslint
    text = data.get("text")
    if not isinstance(text, str) or len(text) > 500_000:
        raise HTTPException(400, "Text fehlt oder ist zu lang.")
    return {"findings": pslint.check(text)}


# 2.49.0: text editor for script and text files (integrity check takes over the new state)
@app.get("/api/repository/text")
def api_repository_text(path: str, user=U):
    from . import repoedit
    return _repo_call(user, repoedit.read, user, path)


@app.post("/api/repository/text")
def api_repository_text_save(data: dict = Body(...), user=U):
    from . import repoedit
    return _repo_call(user, repoedit.save, user, str(data.get("path") or ""), data.get("text"), data.get("sha256"),
                      encoding=data.get("encoding") or None, newline=data.get("newline") or None)


@app.get("/api/repository/text/history")
def api_repository_text_history(path: str, user=U):
    from . import repoedit
    return _repo_call(user, repoedit.history, user, path)


@app.get("/api/repository/text/version")
def api_repository_text_version(path: str, id: int, user=U):
    from . import repoedit
    return _repo_call(user, repoedit.version, user, path, id)


@app.post("/api/repository/mkdir")
def api_repository_mkdir(data: dict = Body(...), user=U):
    if data.get("dirs") is not None:
        return _repo_call(user, repofiles.mkdirs, user, data.get("folder") or "", list(data.get("dirs") or [])[:5000])
    return _repo_call(user, repofiles.mkdir, user, data.get("folder") or "", data.get("name") or "")


@app.post("/api/repository/rename")
def api_repository_rename(data: dict = Body(...), user=U):
    return _repo_call(user, repofiles.rename, user, data.get("path") or "", data.get("name") or "",
                      dry_run=bool(data.get("dry_run")))


@app.post("/api/repository/move")
def api_repository_move(data: dict = Body(...), user=U):
    """Move into a folder (also the "Repository umstrukturieren" wizard): dry_run = preview with the affected
    packages; executing makes a backup first and rolls back on an error."""
    items = [str(x) for x in (data.get("items") or [])][:2000]
    return _repo_call(user, repofiles.move_into, user, items, data.get("dest") or "", dry_run=data.get("dry_run", True) is not False,
                      create_dest=bool(data.get("create_dest")))


@app.post("/api/repository/delete")
def api_repository_delete(data: dict = Body(...), user=U):
    items = [str(x) for x in (data.get("items") or [])][:2000]
    return _repo_call(user, repofiles.delete, user, items, bool(data.get("force")))


@app.post("/api/repository/upload")
def api_repository_upload_start(data: dict = Body(...), user=U):
    return _repo_call(user, repofiles.upload_start, user, data.get("folder") or "", data.get("name") or "", data.get("size"),
                      overwrite=bool(data.get("overwrite")), allow_dup=bool(data.get("allow_duplicate")),
                      replace_used=bool(data.get("replace_used")))


@app.put("/api/repository/upload/{token}")
async def api_repository_upload_chunk(token: str, request: Request, offset: int = 0, user=U):
    from starlette.concurrency import run_in_threadpool
    body = await request.body()
    if len(body) > repofiles.CHUNK:
        _err("Stück zu groß.")
    return await run_in_threadpool(_repo_call, user, repofiles.upload_chunk, user, token, offset, body)


@app.post("/api/repository/upload/{token}/finish")
def api_repository_upload_finish(token: str, data: dict = Body(default={}), user=U):
    return _repo_call(user, repofiles.upload_finish, user, token, allow_dup=bool((data or {}).get("allow_duplicate")))


@app.delete("/api/repository/upload/{token}")
def api_repository_upload_cancel(token: str, user=U):
    return _repo_call(user, repofiles.upload_cancel, user, token)


@app.post("/api/packages/{pid}/repair/suggest")
def api_package_repair_suggest(pid: int, user=U):
    """Repair by fingerprint: find the missing files/folders of the package in the repository again."""
    r = access.need_package(user, pid)
    if not access.can_edit_package(user, r):
        raise HTTPException(403, "Nur wer das Paket ändern darf, kann es reparieren.")
    return _repo_call(user, repofiles.repair_suggest, user, deploy.row_to_package(r))


@app.post("/api/packages/{pid}/repair/apply")
def api_package_repair_apply(pid: int, data: dict = Body(...), user=U):
    r = access.need_package(user, pid)
    if not access.can_edit_package(user, r):
        raise HTTPException(403, "Nur wer das Paket ändern darf, kann es reparieren.")
    pairs = [(str(x.get("old") or ""), str(x.get("new") or "")) for x in (data.get("items") or []) if isinstance(x, dict)][:200]
    return _repo_call(user, repofiles.repair_apply, user, pairs)


# --- Deployments ---------------------------------------------------------------------
@app.get("/api/deployments")
def api_deployments(limit: int = 300, before: int = 0, user=U):
    """Newest first; before = only deployments with a smaller ID (2.45: page through the whole history)."""
    lim = max(1, min(limit, 2000))
    bef = before if before and before > 0 else 2 ** 62
    if access.scoped(user):
        # OU admin: only deployments with at least one of their computers; numbers and names of their targets only
        mine = json.dumps(sorted(access.computer_ids(user)))
        return db.q("""SELECT d.id, d.name, d.source, d.status, d.created_by, d.created_at, d.scheduled_at, d.started_at,
                       d.finished_at, NULL target_label, d.chain_pos, d.chain_len,
                       (SELECT group_concat(computer_name, ', ') FROM (SELECT computer_name FROM deployment_targets t
                          WHERE t.deployment_id=d.id AND t.computer_id IN (SELECT value FROM json_each(?1))
                          ORDER BY computer_name LIMIT 4)) target_names,
                       (SELECT COUNT(*) FROM deployment_targets t WHERE t.deployment_id=d.id
                          AND t.computer_id IN (SELECT value FROM json_each(?1))) total,
                       (SELECT COUNT(*) FROM deployment_targets t WHERE t.deployment_id=d.id AND t.status='success'
                          AND t.computer_id IN (SELECT value FROM json_each(?1))) ok,
                       (SELECT COUNT(*) FROM deployment_targets t WHERE t.deployment_id=d.id AND t.status='failed'
                          AND t.computer_id IN (SELECT value FROM json_each(?1))) failed
                       FROM deployments d WHERE d.id < ?3 AND EXISTS (SELECT 1 FROM deployment_targets t WHERE t.deployment_id=d.id
                          AND t.computer_id IN (SELECT value FROM json_each(?1)))
                       ORDER BY d.id DESC LIMIT ?2""", (mine, lim, bef))
    return db.q("""SELECT d.id, d.name, d.source, d.status, d.created_by, d.created_at, d.scheduled_at, d.started_at,
                   d.finished_at, d.target_label, d.chain_pos, d.chain_len,
                   (SELECT group_concat(computer_name, ', ') FROM (SELECT computer_name FROM deployment_targets t
                      WHERE t.deployment_id=d.id ORDER BY computer_name LIMIT 4)) target_names,
                   (SELECT COUNT(*) FROM deployment_targets t WHERE t.deployment_id=d.id) total,
                   (SELECT COUNT(*) FROM deployment_targets t WHERE t.deployment_id=d.id AND t.status='success') ok,
                   (SELECT COUNT(*) FROM deployment_targets t WHERE t.deployment_id=d.id AND t.status='failed') failed
                   FROM deployments d WHERE d.id < ? ORDER BY d.id DESC LIMIT ?""", (bef, lim))


@app.get("/api/inuse/postponed")
def api_inuse_postponed(user=U):
    """2.56.0: targets postponed by the update lock (program open) - only computers of the user's area."""
    rows = [r for r in inuse.all_postponed() if access.can_computer(user, r["computer_id"])]
    lim = util.ago(days=inuse.warn_days())
    for r in rows:
        r["long"] = (r["since"] or "") <= lim
    return {"rows": rows, "warn_days": inuse.warn_days(), "retry_minutes": inuse.retry_minutes()}


@app.post("/api/inuse/check")
def api_inuse_check(data: dict = Body(...), user=U):
    """2.56.0: start dialog of a manual deployment - on which of the chosen computers is the program open right now?"""
    ids = access.check_ids(user, data.get("computer_ids"))
    pkgs = []
    from . import steps as _steps
    for x in [int(i) for i in data.get("package_ids") or []][:20]:
        pkgs.append(_steps.expand(deploy.row_to_package(access.need_package(user, x))))
    if data.get("winget_id"):
        wid = str(data["winget_id"]).strip()
        if not util.WINGET_ID_RE.match(wid):
            _err("Ungültige winget-ID.")
        pkgs.append(_steps.expand(deploy.adhoc_winget(wid, data.get("action") if data.get("action") in ("install", "upgrade", "uninstall") else "upgrade")))
    busy: dict[int, dict] = {}
    checked, skipped, exempt = 0, 0, []
    for p in pkgs:
        r = inuse.check_many(p, ids)
        checked, skipped = max(checked, r["checked"]), max(skipped, r["skipped"])
        exempt += [x for x in r["exempt"] if x not in exempt]
        for b in r["busy"]:
            cur = busy.setdefault(b["id"], {**b, "procs": []})
            cur["procs"] += [x for x in b["procs"] if x not in cur["procs"]]
    return {"busy": sorted(busy.values(), key=lambda b: b["name"].lower()), "checked": checked, "skipped": skipped, "exempt": exempt}


@app.post("/api/deployments")
def api_deploy(data: dict = Body(...), user=U):
    ids = access.check_ids(user, data.get("computer_ids"))
    label = None
    if data.get("collection_id"):
        ids += access.limit_ids(user, collections_.member_ids(int(data["collection_id"]), fresh=True))
        cname = db.val("SELECT name FROM collections WHERE id=?", (int(data["collection_id"]),))
        label = f"Sammlung: {cname or 'Alle Computer'}"
    sched = (data.get("scheduled_at") or "").replace("T", " ")
    if sched and len(sched) == 16:
        sched += ":00"
    try:
        pids = [int(x) for x in data.get("package_ids") or []]
        for x in pids + ([int(data["package_id"])] if data.get("package_id") else []):
            access.need_package(user, x)  # OU admin: only central and own packages
        if access.scoped(user) and not ids:
            _err("Keine Computer aus Ihrem Bereich ausgewählt.")
        force = bool(data.get("force"))  # 2.68.16: "Erzwingen" - only by hand in this dialog
        hb = bool(data.get("on_heartbeat"))  # 2.68.18: "Bei Heartbeat" - offline computers get it when they come online
        if len(pids) > 1:
            # 2.46: several packages: one deployment per package (own entry), chained - per computer one after another
            pkg = deploy.composite(pids, stop_on_fail=bool(data.get("stop_on_fail", True)))
            from . import steps as _steps
            _ids, ignored = deploy.tenant_filter(_steps.expand(pkg), sorted(set(ids)))
            dids = deploy.create_chain(pids, ids, user["username"], stop_on_fail=bool(data.get("stop_on_fail", True)),
                                       scheduled_at=sched or None, target_label=label, force=force, on_heartbeat=hb)
            return {"id": dids[0], "ids": dids, "ignored": ignored}
        if len(pids) == 1:
            data["package_id"] = pids[0]
        if data.get("package_id"):
            row = db.q1("SELECT * FROM packages WHERE id=?", (int(data["package_id"]),))
            if not row:
                _err("Paket nicht gefunden")
            pkg = deploy.row_to_package(row)
            if force:
                pkg = deploy.forced(pkg)
            from . import steps as _steps
            _ids, ignored = deploy.tenant_filter(_steps.expand(pkg), sorted(set(ids)))
            did = deploy.create(pkg, ids, user["username"], sched or None, package_id=row["id"], target_label=label,
                                on_heartbeat=hb)
            return {"id": did, "ignored": ignored}
        elif data.get("winget_bootstrap"):
            did = deploy.create(deploy.adhoc_bootstrap(), ids, user["username"], sched or None, target_label=label,
                                on_heartbeat=hb)
        elif data.get("winget_id"):
            wid, act = data["winget_id"].strip(), data.get("action") or "upgrade"
            if force and act in ("install", "upgrade"):
                act = "install"  # 2.68.16: forced - install again
            up = deploy.update_package(wid) if act == "upgrade" else None
            if up:
                # 2.41: own update package for this winget ID (current state, all steps)
                return {"id": deploy.update_with_package(up, wid, ids, user["username"], scheduled_at=sched or None,
                                                         target_label=label, on_heartbeat=hb), "update_package": up["name"]}
            wg, cache, skip, ce = wingetcache.split(wid, sorted(set(ids))) if act == "upgrade" else (ids, [], [], None)
            did = None
            if cache:
                # 2.35: computers without winget get the package from the winget cache
                row, cpkg = wingetcache.package_for(ce)
                did = deploy.create(deploy.forced(cpkg) if force else cpkg, cache, user["username"], sched or None,
                                    package_id=row["id"], target_label=label, on_heartbeat=hb)
            if wg or not cache:
                pkg = deploy.adhoc_winget(wid, act)
                if force and act == "install":
                    pkg = deploy.forced(pkg)
                did2 = deploy.create(pkg, wg or ids, user["username"], sched or None, target_label=label, on_heartbeat=hb)
                return {"id": did2, "cache_id": did, "skipped": len(skip) if wg else 0}
            return {"id": did, "cache": True, "skipped": len(skip)}
        else:
            _err("Paket oder winget-ID angeben")
    except ValueError as e:
        _err(_dmsg(user, e))
    return {"id": did}


@app.get("/api/deployments/{did}")
def api_deployment(did: int, user=U):
    d = db.q1("SELECT * FROM deployments WHERE id=?", (did,))
    if not d:
        raise HTTPException(404)
    d["package_changed"] = deploy.package_changed(d)  # 2.35.1: package changed since then -> retry with the current state
    d["package"] = json.loads(d.pop("package_json") or "{}")
    d["targets"] = db.q("SELECT * FROM deployment_targets WHERE deployment_id=? ORDER BY computer_name", (did,))
    if d.get("chain_id"):  # 2.46: the other packages of the same multi-package deployment
        d["chain"] = db.q("SELECT id, name, status, chain_pos FROM deployments WHERE chain_id=? ORDER BY chain_pos", (d["chain_id"],))
    mine = access.computer_ids(user)
    if mine is not None:
        full = all(t["computer_id"] in mine for t in d["targets"])
        d["targets"] = [t for t in d["targets"] if t["computer_id"] in mine]  # OU admin: only their targets
        d["target_label"] = None
        if not full:
            d["package"] = {"name": d["package"].get("name"), "steps": {}}  # do not show the content of a foreign package
    return d


@app.post("/api/deployments/{did}/cancel")
def api_deployment_cancel(did: int, user=U):
    deploy.cancel(did, user["username"])
    return {"ok": True}


def _rerun_current(data):
    """2.39.1: retries take the current state of a changed package unless the user explicitly chose the state of the
    deployment ("current": false). Missing value (e.g. retry from another page) = current state."""
    v = data.get("current")
    return True if v is None else bool(v)


@app.post("/api/deployments/{did}/redeploy")
def api_deployment_redeploy(did: int, data: dict = Body(default={}), user=U):
    try:
        return {"id": deploy.redeploy(did, bool(data.get("failed_only")), user["username"], _rerun_current(data))}
    except ValueError as e:
        _err(_dmsg(user, e))


@app.get("/api/deployments/{did}/failed_steps")
def api_deployment_failed_steps(did: int, user=U):
    try:
        res = deploy.failed_steps(did)
    except ValueError as e:
        _err(e)
    mine = access.computer_ids(user)
    if mine is not None:
        for e in res:
            e["targets"] = [t for t in e["targets"] if t["computer_id"] in mine]
        res = [e for e in res if e["targets"]]
    return res


@app.get("/api/deployments/{did}/steps")
def api_deployment_steps(did: int, current: int = 1, user=U):
    """Steps of the deployment with the result per target - for "Schritte wählen ..." (current=1, the default since
    2.39.1: current package if it was changed; current=0: state of the deployment)."""
    try:
        return deploy.steps_overview(did, access.computer_ids(user), bool(current))
    except ValueError as e:
        _err(e)


@app.post("/api/deployments/{did}/rerun")
def api_deployment_rerun(did: int, data: dict = Body(...), user=U):
    """Repeat with freely chosen steps (all, failed or selected targets)."""
    try:
        return {"id": deploy.rerun_steps(did, data.get("step_ids") or [], data.get("target") or "failed",
                                         data.get("target_ids") or [], user["username"], access.computer_ids(user),
                                         reboot="never" if data.get("reboot") == "never" else None,
                                         current=_rerun_current(data))}
    except ValueError as e:
        _err(_dmsg(user, e))


@app.post("/api/deployments/{did}/retry")
def api_deployment_retry(did: int, data: dict = Body(...), user=U):
    try:
        return {"id": deploy.retry_step(did, str(data.get("step_id") or ""), data.get("mode"), data.get("target_ids") or [],
                                        user["username"], _rerun_current(data))}
    except ValueError as e:
        _err(_dmsg(user, e))


@app.delete("/api/deployments/{did}")
def api_deployment_delete(did: int, user=U):
    if db.val("SELECT status FROM deployments WHERE id=?", (did,)) in ("running", "queued") or \
            db.val("SELECT COUNT(*) FROM deployment_targets WHERE deployment_id=? AND status='running'", (did,), 0):
        _err("Die Bereitstellung läuft noch auf mindestens einem Computer – bitte warten, bis der Abbruch abgeschlossen ist.")
    db.ex("DELETE FROM deployments WHERE id=?", (did,))
    return {"ok": True}


# --- Schedules ----------------------------------------------------------------
@app.get("/api/schedules")
def api_schedules(user=U):
    out = []
    mine = access.computer_ids(user)
    vis = (_visible_collections(user) or set()) if mine is not None else None
    for s in [x for x in schedules.all_schedules() if access.can_see_schedule(user, x)]:
        s.update(schedules.summary(s, mine))
        _sched_view(user, s, mine, vis)
        out.append(s)
    return out


def _sched_view(user, s, mine, vis=None):
    """2.30: editable/runnable for the UI; an OU admin sees only their targets for central schedules.
    vis: visible collections, computed once per request (2.32.5 - not recomputed per schedule in the list)."""
    s["editable"] = access.can_edit_schedule(user, s)
    s["runnable"] = not access.scoped(user) or bool(s.get("tenant_id"))
    s["ou_edit"] = 1 if s.get("ou_edit") else 0
    if mine is not None and not s.get("tenant_id"):
        if vis is None:
            vis = _visible_collections(user) or set()
        s["targets"] = {"computers": [i for i in s["targets"]["computers"] if i in mine],
                        "collections": [c for c in s["targets"]["collections"] if c in vis or c == profiles.ALL_COMPUTERS]}
    return s


@app.get("/api/schedules/{sid}")
def api_schedule(sid: int, user=U):
    s = schedules.get(sid)
    if not s:
        raise HTTPException(404, "Zeitplan nicht gefunden")
    mine = access.computer_ids(user)
    s.update(schedules.summary(s, mine))
    _sched_view(user, s, mine)
    s["history"] = schedules.history(sid)
    if mine is not None:
        s["history"] = [h for h in s["history"] if h["id"] in mine]
    s["deployments"] = db.q("SELECT id, status, created_at, finished_at FROM deployments WHERE schedule_id=? "
                            "ORDER BY id DESC LIMIT 50", (sid,))
    if mine is not None:  # only deployments with their own computers
        s["deployments"] = [d for d in s["deployments"] if access.deployment_targets_in_scope(user, d["id"])[1]]
    return s


def _sched_scope(user, data):
    """OU admin: a schedule always belongs to one of their tenants; packages only central/own; computers only own."""
    if not access.scoped(user):
        return data
    data = {**data, "tenant_id": access.own_tenant_for(user, data.get("tenant_id"))}
    for x in data.get("packages") or []:
        access.need_package(user, x)
    tg = data.get("targets") or {}
    access.check_ids(user, tg.get("computers"))
    own_cols = {c for t in access.tenants(user) for c in access.tenant_cols(t)}
    tids = access.tenant_ids(user)
    own_cols |= {r["id"] for r in db.q("SELECT id, tenant_id FROM collections WHERE tenant_id IS NOT NULL") if r["tenant_id"] in tids}
    for c in tg.get("collections") or []:
        try:
            c = int(c)
        except (TypeError, ValueError):
            c = -1
        if c not in own_cols:
            raise HTTPException(403, "Als Sammlung sind nur die Ihres Mandanten und Ihre eigenen möglich – einzelne Computer wählen Sie unter „Computer“.")
    return data


@app.post("/api/schedules")
def api_schedule_create(data: dict = Body(...), user=U):
    data = _sched_scope(user, data)
    try:
        sid = schedules.save(None, data, user["username"])
    except ValueError as e:
        _err(e)
    db.ex("UPDATE schedules SET ou_edit=? WHERE id=?", (_ou_edit_flag(user, data), sid))
    pklog.info("deploy", f"Zeitplan '{data.get('name')}' angelegt.", user=user["username"])
    return {"id": sid}


@app.put("/api/schedules/{sid}")
def api_schedule_update(sid: int, data: dict = Body(...), user=U):
    old = schedules.get(sid)
    if not old:
        raise HTTPException(404)
    data = _sched_scope(user, data)
    try:
        schedules.save(sid, data, user["username"])
    except ValueError as e:
        _err(e)
    db.ex("UPDATE schedules SET ou_edit=? WHERE id=?", (_ou_edit_flag(user, data, old), sid))
    pklog.info("deploy", f"Zeitplan '{data.get('name')}' geändert.", user=user["username"])
    return {"ok": True}


@app.delete("/api/schedules/{sid}")
def api_schedule_delete(sid: int, user=U):
    db.ex("DELETE FROM schedules WHERE id=?", (sid,))
    db.ex("DELETE FROM schedule_resets WHERE schedule_id=?", (sid,))
    pklog.info("deploy", f"Zeitplan #{sid} gelöscht.", user=user["username"])
    return {"ok": True}


@app.post("/api/schedules/{sid}/run")
def api_schedule_run(sid: int, data: dict = Body(default={}), user=U):
    s = schedules.get(sid)
    if not s:
        raise HTTPException(404)
    try:
        return schedules.fire(s, access.check_ids(user, data.get("ids")) or None, reason="manuell", user=user["username"],
                              force=bool(data.get("force")))
    except ValueError as e:
        _err(e)


@app.get("/api/schedules/{sid}/preview")
def api_schedule_preview(sid: int, user=U):
    s = schedules.get(sid)
    if not s:
        raise HTTPException(404)
    return schedules.preview(s, access.computer_ids(user))


@app.post("/api/schedules/{sid}/duplicate")
def api_schedule_dup(sid: int, user=U):
    s = schedules.get(sid)
    if not s:
        raise HTTPException(404)
    s["name"] += " (Kopie)"
    s["enabled"] = 0
    for t in s["triggers"]:
        t.pop("id", None)
    if access.scoped(user):
        # 2.30: OU admin copies as a template - the copy belongs to their tenant, only with their packages and computers
        if not access.may_build(user):
            raise HTTPException(403, "Eigene Pakete und Zeitpläne sind für Ihren Mandanten nicht freigegeben.")
        mine = access.computer_ids(user)
        _sched_view(user, s, mine)
        s["tenant_id"] = access.own_tenant_for(user, s.get("tenant_id") if s.get("tenant_id") in
                                               [t["id"] for t in access.build_tenants(user)] else None)
        s["packages"] = [p for p in s["packages"] if (r := db.q1("SELECT * FROM packages WHERE id=?", (p,))) and access.can_see_package(user, r)]
        s["targets"]["collections"] = [c for c in s["targets"]["collections"] if c != profiles.ALL_COMPUTERS]
        try:
            s = _sched_scope(user, s)
        except HTTPException:
            s["targets"]["collections"] = []
        if not s["targets"]["computers"] and not s["targets"]["collections"]:
            t = db.q1("SELECT collection_id, collection_ids FROM tenants WHERE id=?", (s["tenant_id"],))
            s["targets"]["collections"] = access.tenant_cols(t)[:1] if t else []
    try:
        nid = schedules.save(None, s, user["username"])
    except ValueError as e:
        _err(e)
    db.ex("UPDATE schedules SET ou_edit=? WHERE id=?", (_ou_edit_flag(user, {}, s), nid))
    return {"id": nid}


@app.post("/api/schedules/{sid}/reset")
def api_schedule_reset(sid: int, data: dict = Body(default={}), user=U):
    ids = access.check_ids(user, data.get("ids"))
    if access.scoped(user) and not ids:
        ids = sorted(access.computer_ids(user))  # OU admin: "all" = all of their computers
        if not ids:
            return {"ok": True}
    now = util.now()
    if ids:
        db.ex(f"DELETE FROM schedule_targets WHERE schedule_id=? AND computer_id IN ({','.join('?' * len(ids))})", (sid, *ids))
    else:
        db.ex("DELETE FROM schedule_targets WHERE schedule_id=?", (sid,))
    # 2.63.0: also for winget updates - failed attempts before now no longer hold the computer back
    # (wait after a failure, max. failed attempts); before, the reset did not affect winget schedules at all
    for cid in (ids or [0]):
        db.ex("""INSERT INTO schedule_resets(schedule_id, computer_id, at) VALUES(?,?,?)
                 ON CONFLICT(schedule_id, computer_id) DO UPDATE SET at=excluded.at""", (sid, cid, now))
    return {"ok": True}


# --- Tenants -------------------------------------------------------------------------------
def _tenant_cols_in(data):
    """2.29.9: Collections of the tenant from the request - collection_ids (list) or, as before, collection_id."""
    raw = data.get("collection_ids")
    if raw is None:
        raw = [data.get("collection_id")]
    if not isinstance(raw, list):
        _err("Sammlungen als Liste angeben.")
    cols = []
    for c in raw:
        if c in (None, "", 0, "0"):
            continue
        try:
            c = int(c)
        except (TypeError, ValueError):
            _err("Ungültige Sammlung.")
        if not db.val("SELECT 1 FROM collections WHERE id=? AND type != 'folder'", (c,)):
            _err("Sammlung nicht gefunden.")
        if db.val("SELECT tenant_id FROM collections WHERE id=?", (c,)):
            _err("Diese Sammlung hat ein OU-Admin angelegt – als Bereich eines Mandanten bitte eine Sammlung des Hauptadmins wählen.")
        if c not in cols:
            cols.append(c)
    if len(cols) > 50:
        _err("Höchstens 50 Sammlungen je Mandant.")
    return cols  # empty = no restriction (only permitted without OU admins)


def _tenant_values(data, tid=None):
    """-> (name, description, collection_id, repo_folder, admin_group, allow_packages, admin_group_dn, admin_group_sid)"""
    name = (data.get("name") or "").strip()
    if not name:
        _err("Name fehlt.")
    cols = _tenant_cols_in(data)
    col = cols[0] if cols else None
    folder = (data.get("repo_folder") or "").strip().strip("\\/")
    folder = "\\".join(x for x in folder.replace("/", "\\").split("\\") if x not in ("", "."))
    if ".." in folder.split("\\"):
        _err("Ungültiger Repository-Ordner.")
    try:
        repofiles.check_tenant_folder(folder, tid)
    except repofiles.RepoError as e:
        _err(e)
    group = re.sub(r"[\x00-\x1f]", "", str(data.get("admin_group") or "")).strip()[:400]
    had_ou = bool(tid and db.val("SELECT COALESCE(ou_ever, 0) OR COALESCE(admin_group, '') != '' FROM tenants WHERE id=?", (tid,)))
    if (group or had_ou) and (not cols or profiles.ALL_COMPUTERS in cols):
        _err("Für OU-Admins bitte eine Sammlung wählen (z. B. die OU) – sonst wüssten sie nicht, welche Computer sie betreuen."
             + (" Dieser Mandant hatte bereits OU-Admins: ohne Sammlung erreichten seine Pakete und Zeitpläne keinen Computer."
                if had_ou and not group else ""))
    dn = sid = None
    old = db.q1("SELECT admin_group, admin_group_dn, admin_group_sid FROM tenants WHERE id=?", (tid,)) if tid else None
    if group and old and (old.get("admin_group") or "") == group and old.get("admin_group_sid"):
        dn, sid = old.get("admin_group_dn"), old["admin_group_sid"]  # group unchanged: can be saved without AD
    elif group:
        if group.lower() == str(config.ACCESS_GROUP or "").strip().lower():
            _err("Das ist die Gruppe der Hauptadmins – für OU-Admins eine eigene Gruppe wählen.")
        # The group is now resolved unambiguously (DN + SID); at logon only this group counts
        try:
            c = ad.service_conn()
        except Exception as e:
            _err(f"Das AD ist gerade nicht erreichbar – die Gruppe lässt sich nicht prüfen ({e}). Bitte später erneut speichern.")
        try:
            dn, sid = ad.resolve_group_strict(c, group)
        except ad.ADError as e:
            _err(e)
        finally:
            try:
                c.unbind()
            except Exception:
                pass
        acc = str(config.ACCESS_GROUP or "")
        if acc and "=" in acc and ad.norm_dn(acc) == ad.norm_dn(dn):
            _err("Das ist die Gruppe der Hauptadmins – für OU-Admins eine eigene Gruppe wählen.")
    allow = 1 if (data.get("allow_packages") and group) else 0
    return (name[:120], (data.get("description") or "").strip()[:1000], col, folder[:300], group or None, allow, dn, sid)


@app.get("/api/tenants")
def api_tenants(user=U):
    rows = access.tenants(user) if access.scoped(user) else db.q("SELECT * FROM tenants ORDER BY name COLLATE NOCASE")
    for r in rows:
        r["packages"] = db.val("SELECT COUNT(*) FROM packages WHERE tenant_id=?", (r["id"],), 0)
        r["schedules"] = db.val("SELECT COUNT(*) FROM schedules WHERE tenant_id=?", (r["id"],), 0)
        cols = access.tenant_cols(r)
        r["collection_ids"] = cols
        names = [db.val("SELECT name FROM collections WHERE id=?", (c,)) for c in cols]
        r["collection"] = ", ".join(n for n in names if n) or None
    return rows


@app.post("/api/tenants")
def api_tenant_create(data: dict = Body(...), user=U):
    v = _tenant_values(data)
    tid = db.ex("INSERT INTO tenants(name, description, collection_id, repo_folder, admin_group, allow_packages, admin_group_dn, "
                "admin_group_sid, ou_ever, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)", (*v, 1 if v[4] else 0, util.now()))
    pklog.info("system", f"Mandant '{v[0]}' angelegt" + (f" (OU-Admins: {v[4]})" if v[4] else "") + ".", user=user["username"])
    _tenant_quota(tid, data)
    _tenant_scripts(tid, data, user)
    db.ex("UPDATE tenants SET collection_ids=? WHERE id=?", (json.dumps(_tenant_cols_in(data)), tid))
    _tenants_changed()
    _tenant_folder_bg(tid)
    return {"id": tid}


def _tenant_quota(tid, data):
    q = data.get("quota_mb")
    if q in (None, ""):
        q = None
    else:
        try:
            q = max(0, min(10 ** 7, int(q)))
        except (TypeError, ValueError):
            _err("Speicherkontingent: bitte eine Zahl in MB (0 = unbegrenzt, leer = Standard).")
    db.ex("UPDATE tenants SET quota_mb=? WHERE id=?", (q, tid))


def _tenant_scripts(tid, data, user, old=None):
    """2.29.1: Script steps (command, PowerShell, custom uninstall command) only with "eigene Pakete" - default off."""
    on = 1 if (data.get("allow_scripts") and db.val("SELECT allow_packages FROM tenants WHERE id=?", (tid,))) else 0
    db.ex("UPDATE tenants SET allow_scripts=? WHERE id=?", (on, tid))
    if on != int((old or {}).get("allow_scripts") or 0):
        name = db.val("SELECT name FROM tenants WHERE id=?", (tid,))
        if on:
            pklog.warn("system", f"Mandant '{name}': Skript-Schritte für OU-Admins erlaubt.", user=user["username"])
        else:
            pklog.info("system", f"Mandant '{name}': Skript-Schritte für OU-Admins nicht erlaubt.", user=user["username"])


def _tenant_folder_bg(tid):
    """Tenant may build own packages: assign repository folder (immediately) and create it (in the background - SMB)."""
    try:
        folder = repofiles.ensure_tenant_folder(tid, create=False)
    except Exception:
        folder = None
    if folder:
        import threading as _th
        _th.Thread(target=repofiles.ensure_tenant_folder, args=(tid,), name="pk-tenant-folder", daemon=True).start()


def _tenants_changed(tid=None):
    """Tenants changed: recompute scopes. Changed/deleted tenants: end their OU admin sessions immediately
    (log in again = check again) - also so that a reused tenant ID never maps to an old session."""
    access.flush()
    auth._checked.clear()
    if tid:
        gone = [r["token_hash"] for r in db.q(
            "SELECT token_hash FROM sessions WHERE scope IS NOT NULL AND EXISTS (SELECT 1 FROM json_each(sessions.scope) j "
            "WHERE j.value = ?)", (int(tid),))]
        for th in gone:
            auth.end_session(th, "Mandant geändert")


@app.put("/api/tenants/{tid}")
def api_tenant_update(tid: int, data: dict = Body(...), user=U):
    old = db.q1("SELECT * FROM tenants WHERE id=?", (tid,))
    if not old:
        raise HTTPException(404)
    v = _tenant_values(data, tid)
    db.ex("UPDATE tenants SET name=?, description=?, collection_id=?, repo_folder=?, admin_group=?, allow_packages=?, "
          "admin_group_dn=?, admin_group_sid=?, ou_ever=MAX(COALESCE(ou_ever, 0), ?) WHERE id=?", (*v, 1 if v[4] else 0, tid))
    pklog.info("system", f"Mandant '{v[0]}' geändert" + (f" (OU-Admins: {v[4]})" if v[4] else "") + ".", user=user["username"])
    _tenant_quota(tid, data)
    _tenant_scripts(tid, data, user, old)
    new_cols = _tenant_cols_in(data)
    db.ex("UPDATE tenants SET collection_ids=? WHERE id=?", (json.dumps(new_cols), tid))
    _tenant_folder_bg(tid)
    changed = (old.get("admin_group_sid") != v[7] or old.get("admin_group_dn") != v[6] or access.tenant_cols(old) != new_cols or int(old.get("allow_packages") or 0) != v[5]
               or (old.get("repo_folder") or "") != v[3])
    _tenants_changed(tid if changed else None)
    return {"ok": True}


@app.delete("/api/tenants/{tid}")
def api_tenant_delete(tid: int, user=U):
    n = db.val("SELECT COUNT(*) FROM packages WHERE tenant_id=?", (tid,), 0)
    if n:
        _err(f"Dem Mandanten sind noch {n} Paket(e) zugeordnet – bitte erst umhängen oder löschen.")
    n = db.val("SELECT COUNT(*) FROM schedules WHERE tenant_id=?", (tid,), 0)
    if n:
        # Do not silently make it "central" - an OU admin's schedule would otherwise run on all computers
        _err(f"Dem Mandanten sind noch {n} Zeitplan/Zeitpläne zugeordnet – bitte erst umhängen oder löschen.")
    db.ex("DELETE FROM tenants WHERE id=?", (tid,))
    _tenants_changed(tid)
    return {"ok": True}


# --- Reports ------------------------------------------------------------------------------
@app.get("/api/reports")
def api_reports(user=U):
    return reports.definitions()


def _report_params(user, request):
    """2.30: Report parameters - internal ones (with "_") never from the request; OU admin: only own computers and only
    collections they see."""
    params = {k: v for k, v in request.query_params.items() if not k.startswith("_")}
    mine = access.computer_ids(user)
    if mine is not None:
        params["_scope"] = json.dumps(sorted(mine))
        c = str(params.get("collection") or "")
        if c and (not c.isdigit() or int(c) not in (_visible_collections(user) or set())):
            raise HTTPException(404, "Sammlung nicht gefunden")
    return params


# --- Custom reports ---------------------------------------------------------------------------
@app.get("/api/customreports/{rid}")
def api_customreport(rid: int, user=U):
    r = customreports.get(rid)
    if not r:
        raise HTTPException(404, "Bericht nicht gefunden")
    if access.scoped(user):
        return {**r, "usage": []}  # OU admin: read only - where the report is used is up to the main admin
    return {**r, "usage": customreports.usage(rid)}


@app.post("/api/customreports")
def api_customreport_new(data: dict = Body(...), user=U):
    return _act(customreports.save, None, data, user["username"])


@app.put("/api/customreports/{rid}")
def api_customreport_save(rid: int, data: dict = Body(...), user=U):
    return _act(customreports.save, rid, data, user["username"])


@app.delete("/api/customreports/{rid}")
def api_customreport_delete(rid: int, user=U):
    _act(customreports.delete, rid, user["username"])
    return {"ok": True}


@app.post("/api/customreports/{rid}/duplicate")
def api_customreport_dup(rid: int, user=U):
    return _act(customreports.duplicate, rid, user["username"])


@app.post("/api/customreports/preview")
def api_customreport_preview(data: dict = Body(...), user=U):
    """Preview of the (not yet saved) definition: first 200 rows."""
    def run_():
        c = customreports.clean({**data, "name": data.get("name") or "Vorschau"})
        t0 = time.time()
        res = customreports.execute(c["definition"], limit=200)
        for row in res["rows"]:
            row.pop("_cid", None)
        return {**res, "ms": int((time.time() - t0) * 1000)}
    try:
        return run_()
    except sqlite3.OperationalError as e:
        _err(f"Abfrage nicht möglich: {e}")
    except ValueError as e:
        _err(e)


@app.get("/api/reports/{key}")
def api_report(key: str, request: Request, user=U):
    params = _report_params(user, request)
    try:
        return reports.run(key, params)
    except ValueError as e:
        _err(e)


@app.get("/api/reports/{key}/csv")
def api_report_csv(key: str, request: Request, user=U):
    params = _report_params(user, request)
    try:
        res = reports.run(key, params)
    except ValueError as e:
        _err(e)
    pklog.info("report", f"Bericht '{res['title']}' exportiert.", user=user["username"])
    fn = f"pocketknife_{notify._slug(res['title']) if key.startswith(customreports.PREFIX) else key}_{util.now()[:10]}.csv"
    return PlainTextResponse(reports.to_csv(res["columns"], res["rows"]), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{fn}"'})


# --- Email: SMTP, report delivery, notifications ----------------------------------------
_PREVIEWS = {}  # token -> (time, html, user) - short-lived mail previews


def _mail(fn, *a):
    try:
        return fn(*a)
    except (ValueError, mailer.MailError) as e:
        _err(e)


@app.get("/api/mail/settings")
def api_mail_settings(user=U):
    return mailer.settings()


@app.put("/api/mail/settings")
def api_mail_settings_save(data: dict = Body(...), user=U):
    return _mail(mailer.save, data, user["username"])


@app.post("/api/mail/test")
def api_mail_test(data: dict = Body(default={}), user=U):
    return _mail(mailer.test, data.get("to") or "", user["username"])


@app.get("/api/mail/reports")
def api_mail_reports(user=U):
    return {"subscriptions": notify.all_subscriptions(), "configured": mailer.configured(),
            "default_to": mailer.settings()["to"]}


@app.post("/api/mail/reports")
def api_mail_report_new(data: dict = Body(...), user=U):
    return _mail(notify.save, None, data, user["username"])


@app.put("/api/mail/reports/{sid}")
def api_mail_report_save(sid: int, data: dict = Body(...), user=U):
    return _mail(notify.save, sid, data, user["username"])


@app.delete("/api/mail/reports/{sid}")
def api_mail_report_delete(sid: int, user=U):
    _mail(notify.delete, sid, user["username"])
    return {"ok": True}


@app.post("/api/mail/reports/{sid}/send")
def api_mail_report_send(sid: int, data: dict = Body(default={}), user=U):
    to = _mail(mailer.parse_recipients, data.get("to"), "Empfänger") if (data.get("to") or "").strip() else None
    r = _mail(notify.send_subscription, sid, "manuell", user["username"], to)
    return {"ok": True, **(r or {})}


@app.post("/api/mail/reports/preview")
def api_mail_report_preview(data: dict = Body(...), user=U):
    """Preview from the (not yet saved) inputs of the editor."""
    s = _mail(notify.clean, {**data, "name": data.get("name") or "Vorschau"})
    subject, body, _t, files, total = _mail(notify.build, s)
    now = time.time()
    for k in [k for k, v in _PREVIEWS.items() if now - v[0] > 600]:
        _PREVIEWS.pop(k, None)
    token = secrets.token_urlsafe(16)
    _PREVIEWS[token] = (now, body, user["username"])
    return {"subject": subject, "url": f"/api/mail/view/{token}", "rows": total,
            "attachments": [{"name": n, "size": len(d)} for n, d, _m in files]}


@app.get("/api/mail/view/{token}")
def api_mail_view(token: str, user=U):
    v = _PREVIEWS.get(token)
    if not v or v[2] != user["username"]:
        raise HTTPException(404, "Vorschau abgelaufen")
    return HTMLResponse(v[1])


@app.get("/api/mail/alerts")
def api_mail_alerts(user=U):
    return {"alerts": notify.alerts_overview(), "configured": mailer.configured(), "default_to": mailer.settings()["to"]}


@app.put("/api/mail/alerts/{key}")
def api_mail_alert_save(key: str, data: dict = Body(...), user=U):
    return _mail(notify.save_alert, key, data, user["username"])


@app.post("/api/mail/alerts/{key}/preview")
def api_mail_alert_preview(key: str, data: dict = Body(default={}), user=U):
    if not notify.alert_def(key):
        raise HTTPException(404, "Nicht gefunden")
    return _mail(notify.preview_alert, key, data)


@app.post("/api/mail/alerts/check")
def api_mail_alerts_check(user=U):
    if not mailer.configured():
        _err("E-Mail ist nicht eingerichtet oder deaktiviert.")
    res = notify.check_alerts()
    return {"sent": sum(1 for r in res.values() if r.get("sent")), "checked": len(res),
            "errors": [r["error"] for r in res.values() if r.get("error")]}


# --- Log ------------------------------------------------------------------------------
def _log_query(level, category, q, limit, user=None):
    sql, p = "SELECT l.*, c.name computer FROM logs l LEFT JOIN computers c ON c.id=l.computer_id WHERE 1=1", []
    if access.scoped(user):
        w, wp = access.sql_in(user, "l.computer_id")  # OU admin: only entries for their computers
        sql += " AND " + w
        p += wp
    if level:
        sql += " AND l.level=?"
        p.append(level)
    if category:
        sql += " AND l.category=?"
        p.append(category)
    if q:
        sql += " AND (l.message LIKE ? ESCAPE '\\' OR l.username LIKE ? ESCAPE '\\' OR c.name LIKE ? ESCAPE '\\')"
        p += [util.like_pattern(q)] * 3
    sql += " ORDER BY l.id DESC LIMIT ?"
    p.append(max(1, min(int(limit), 20000)))
    return db.q(sql, p)


@app.get("/api/logs")
def api_logs(level: str = "", category: str = "", q: str = "", limit: int = 1000, user=U):
    return _log_query(level, category, q, limit, user)


@app.get("/api/logs/csv")
def api_logs_csv(level: str = "", category: str = "", q: str = "", limit: int = 20000, user=U):
    rows = _log_query(level, category, q, limit, user)
    cols = [{"key": k, "label": l} for k, l in (("ts", "Zeit"), ("level", "Stufe"), ("category", "Kategorie"),
                                                 ("computer", "Computer"), ("username", "Benutzer"), ("message", "Meldung"))]
    return PlainTextResponse(reports.to_csv(cols, rows), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="pocketknife_log_{util.now()[:10]}.csv"'})


# --- Settings / system ------------------------------------------------------------------
# Changeable via PUT /api/settings - AD settings and internal states only via their own endpoints
INTERNAL_SETTINGS = {"ldap_cert_fingerprint", "ldap_cert_fingerprints", "ldap_cert_pending", "ad_filter", "ad_containers",
                     "ad_last_sync", "ad_last_status", "ad_sync_minutes", "ad_remove_missing", "ad_auto_sync",
                     "ad_sync_disabled", "ad_ou_collections", "ad_group_collections",
                     "proxy_url", "proxy_user", "proxy_clients",
                     "update_check_enabled", "update_repo", "winget_cache_all",
                     # 2.35: winget cache only via /api/wingetcache/settings (folder checked: own, empty folder)
                     "winget_cache_folder", "winget_cache_locale", "winget_cache_max_mb", "winget_cache_auto",
                     "winget_bootstrap_tag",  # 2.28: only via /api/system/updates (checked)
                     "pkg_run_as",  # 2.39: only via /api/settings/pkg-run-as (confirmation, log)
                     # 2.40: only via /api/updstatus. Proxy: only via /api/system/proxy (checked, password in the vault)
                     "update_grace_days", "update_msrc", "update_tree"}
def rebootmsg_clean(v, limit):
    from . import rebootmsg
    return rebootmsg.clean(v, limit)


EDITABLE = [k for k in db.DEFAULT_SETTINGS if k not in INTERNAL_SETTINGS]
# limits for numeric values (min, max)
SETTING_BOUNDS = {"repo_upload_max_mb": (1, 102400), "repo_tenant_quota_mb": (0, 10 ** 7), "integrity_full_start": (0, 23), "integrity_full_end": (0, 24), "integrity_full_mbps": (5, 1000),
                  "integrity_full_enabled": (0, 1), "heartbeat_minutes": (1, 1440), "scan_online_delay_minutes": (0, 120), "scan_concurrency": (1, 64), "deploy_concurrency": (1, 64),
                  "deploy_timeout_minutes": (1, 1440), "winget_refresh_hours": (1, 720), "backup_keep": (1, 365),
                  "backup_hour": (0, 23), "db_maintenance_hour": (0, 23), "scan_interval_hours": (1, 8760), "du_scan_depth": (1, 8),
                  "rule_retry_hours": (1, 8760), "session_idle_minutes": (5, 720), "kiosk_max_per_day": (1, 500),
                  "dns_cache_minutes": (0, 1440), "identity_recheck_hours": (1, 168), "winget_release_days": (1, 365),
                  "wol_repeat": (1, 10), "wol_wait_seconds": (0, 900),
                  "inuse_enabled": (0, 1), "inuse_retry_minutes": (5, 1440), "inuse_warn_days": (1, 365),
                  "inuse_stage": (0, 1)}


# --- Remote sessions (RDP/VNC in the browser) -------------------------------------------------
@app.get("/api/remote/status")
def api_remote_status(computer_id: int = 0, user=U):
    # 2.37: main admin, computer of a tenant with OU admins -> notice before "own logon"
    tn = remote_desktop.tenant_names(computer_id) if computer_id and not access.scoped(user) and access.can_computer(user, computer_id) else []
    return {"tenant_names": tn, "guacd": remote_desktop.guacd_status(), "own_login": remote_desktop.own_login(user["token_hash"]),
            "sso_enabled": bool(db.setting("remote_sso")), "keyboard": db.setting("remote_keyboard"),
            "layouts": remote_desktop.LAYOUTS, "color_depths": remote_desktop.COLOR_DEPTHS,
            "ports": remote_desktop.DEFAULT_PORTS, "vnc_password_set": bool(remote_desktop.vnc_password())}


@app.put("/api/remote/vnc_password")
def api_remote_vnc_password(data: dict = Body(...), user=U):
    pw = data.get("password") or ""
    if data.get("clear"):
        pw = ""
    elif not pw:
        _err("Bitte ein Kennwort eingeben (oder „Entfernen“ wählen).")
    if len(pw) > 256 or any(ord(ch) < 32 for ch in pw):
        _err("Ungültiges Kennwort.")
    remote_desktop.set_vnc_password(pw)
    pklog.info("system", "Zentrales VNC-Kennwort " + ("gesetzt." if pw else "entfernt."), user=user["username"])
    return {"ok": True, "vnc_password_set": bool(pw)}


@app.post("/api/remote/connect")
def api_remote_connect(data: dict = Body(...), user=U):
    c = db.q1("SELECT * FROM computers WHERE id=?", (access.need_computer(user, data.get("computer_id")),))
    if access.scoped(user):
        if data.get("auth") == "central":
            # The central VNC password also applies to foreign computers - not for OU admins
            raise HTTPException(403, "Das zentrale VNC-Kennwort ist nur für Hauptadmins.")
        data = {**data, "port": None}  # Default port: credentials never go to an arbitrary service
    if not c:
        raise HTTPException(404, "Computer nicht gefunden")
    try:
        token = remote_desktop.prepare(c, user, user["token_hash"], data)
    except ValueError as e:
        _err(e)
    return {"token": token, "computer": c["name"], "host": c["dns_name"] or c["name"], "protocol": data.get("protocol") or "rdp"}


@app.get("/api/remote/sessions")
def api_remote_sessions(user=U):
    rows = remote_desktop.active()
    if access.scoped(user):
        rows = [r for r in rows if r.get("user") == user["username"]]  # OU admin: only their own sessions
    return rows


@app.delete("/api/remote/sessions/{sid}")
def api_remote_kill(sid: str, user=U):
    if access.scoped(user) and not any(r["id"] == sid and r.get("user") == user["username"] for r in remote_desktop.active()):
        raise HTTPException(404, "Sitzung nicht gefunden")
    if not remote_desktop.kill(sid, user["username"]):
        raise HTTPException(404, "Sitzung nicht gefunden")
    pklog.info("remote", f"Fernsitzung {sid} beendet.", user=user["username"])
    return {"ok": True}


@app.websocket("/api/remote/tunnel")
async def ws_remote_tunnel(websocket: WebSocket):
    s = auth.session_for(websocket.cookies.get(auth.COOKIE))
    origin = (websocket.headers.get("origin") or "").split("://", 1)[-1]
    if not s or s.get("role") != "admin" or origin != websocket.headers.get("host"):
        await websocket.close(code=1008)
        return
    await remote_desktop.tunnel(websocket, s["token_hash"])


# --- Certificate of the web UI ------------------------------------------------
def _b64(v):
    import base64
    if not v:
        return b""
    try:
        return base64.b64decode(v.split(",", 1)[1] if v.startswith("data:") else v, validate=False)
    except ValueError:
        _err("Datei nicht lesbar")


def _cert_args(data):
    kind = data.get("kind") if data.get("kind") in ("pfx", "pem") else "pem"
    return (kind, _b64(data.get("data")), data.get("password") or "", _b64(data.get("key")), data.get("key_password") or "")


@app.get("/api/tls")
def api_tls(user=U):
    return tls.info()


@app.get("/api/tls/cert")
def api_tls_cert(user=U):
    return Response(tls.current_pem(), media_type="application/x-pem-file",
                    headers={"Content-Disposition": f'attachment; filename="{config.PUBLIC_HOSTNAME}.crt"'})


@app.post("/api/tls/check")
def api_tls_check(data: dict = Body(...), user=U):
    try:
        return tls.preview(*_cert_args(data))
    except tls.CertError as e:
        _err(e)


@app.post("/api/tls/install")
def api_tls_install(data: dict = Body(...), user=U):
    try:
        return tls.install(*_cert_args(data), user=user["username"])
    except tls.CertError as e:
        _err(e)


@app.post("/api/tls/csr")
def api_tls_csr(data: dict = Body(...), user=U):
    names = [n.strip() for n in re.split(r"[\s,;]+", data.get("names") or "") if n.strip()]
    try:
        return {"csr": tls.create_csr(data.get("cn"), names, data.get("org") or "", data.get("ou") or "", data.get("country") or "",
                                      data.get("key_type") or "rsa3072", user=user["username"])}
    except tls.CertError as e:
        _err(e)


@app.delete("/api/tls/csr")
def api_tls_csr_drop(user=U):
    tls.drop_csr(user=user["username"])
    return {"ok": True}


@app.post("/api/tls/selfsigned")
def api_tls_selfsigned(user=U):
    return tls.reset_self_signed(user=user["username"])


@app.post("/api/tls/restore")
def api_tls_restore(data: dict = Body(...), user=U):
    try:
        return tls.restore(data.get("name"), user=user["username"])
    except (tls.CertError, OSError) as e:
        _err(e)


@app.get("/api/settings")
def api_settings(user=U):
    return db.all_settings()


def _unc_share(path):
    """(server, share) of a UNC path in lowercase, otherwise None (local folder under /repo)."""
    p = str(path or "").strip().replace("/", "\\")
    if not p.startswith("\\\\"):
        return None
    parts = [x for x in p.strip("\\").split("\\") if x]
    return (parts[0].lower() if parts else "", parts[1].lower() if len(parts) > 1 else "")


REPO_CONFIRM_MSG = ("Server oder Freigabe des Repositorys geändert – bitte zur Bestätigung das Kennwort des "
                    "Zugriffskontos ({0}) eingeben. So wird es nie versehentlich an einen anderen Server geschickt.")


def _check_repo_change(data):
    """New server/share: the password of the repository account must be confirmed - otherwise
    POCKET KNIFE would send the stored credentials to a server that someone merely typed (or mistyped)."""
    from . import auth
    new = _unc_share(data.get("repo_path"))
    if new is None or new == _unc_share(db.setting("repo_path")):
        return
    stored = config.repo_password()
    if not stored:
        return  # nothing stored that could leak
    given = data.get("repo_password_confirm")
    if not given:
        _err(REPO_CONFIRM_MSG.format(config.repo_login() or "?"))
    if not auth._eq(given, stored):
        _err("Das Kennwort passt nicht zum gespeicherten Repository-/Dienstkonto – Repository-Pfad nicht geändert.")


def _test_ldap_change(data):
    """2.61.0: before a new connection type to the AD or a new strict check takes effect, test it with the service account -
    with the TARGET values of this request (audit 2026-11: the strict check used to be tested with the old value, so
    "without certificate" + "strict" could pass the test via NTLM and then lock everyone out)."""
    if "ldap_security" not in data and "ldap_cert_strict" not in data:
        return
    raw = str(data.get("ldap_security", db.setting_raw("ldap_security") or "") or "").strip().lower()
    if raw and raw not in ad.SECURITY_MODES:
        _err("Unbekannte Verbindungsart zum AD.")
    new_mode = ad.security(raw or config.LDAP_SECURITY)
    try:
        new_strict = bool(int(float(data.get("ldap_cert_strict", db.setting("ldap_cert_strict")) or 0)))
    except (TypeError, ValueError):
        new_strict = bool(db.setting("ldap_cert_strict"))
    changed = new_mode != ad.security() or (new_mode == "sasl" and new_strict != bool(db.setting("ldap_cert_strict")))
    if not changed or not config.service_user():
        return
    res: dict = {}
    try:
        tc = ad.bind(config.service_upn(), config.service_password(), res, mode=new_mode, strict=new_strict)
    except ad.ADError as e:
        _err(f"Nicht umgestellt – mit „{ad.SECURITY_LABELS[new_mode]}“ klappt die Verbindung nicht: {e}")
    if tc is None:
        text, _acc = guard.explain(f"{res.get('description', '')} {res.get('message', '')}")
        _err("Nicht umgestellt – das Dienstkonto wurde abgelehnt. " + (text or "Benutzer/Kennwort prüfen."))
    tc.unbind()


@app.put("/api/settings")
def api_settings_save(data: dict = Body(...), user=U):
    changed = []
    if "repo_path" in data and str(data.get("repo_path") or "").strip() != str(db.setting("repo_path") or "").strip():
        _check_repo_change(data)
    _test_ldap_change(data)
    for k, v in data.items():
        if k not in EDITABLE:
            continue
        if isinstance(db.DEFAULT_SETTINGS[k], int):
            try:
                v = int(float(v))
            except (TypeError, ValueError):
                _err(f"Ungültiger Wert für {k}")
            if v < 0:
                _err(f"Ungültiger Wert für {k}")
            lo, hi = SETTING_BOUNDS.get(k, (0, 10 ** 9))
            if not lo <= v <= hi:
                _err(f"Wert für {k} muss zwischen {lo} und {hi} liegen.")
        if k == "remote_keyboard" and v not in remote_desktop.LAYOUTS:
            _err("Unbekanntes Tastaturlayout.")
        if k == "remote_sso" and not v:
            remote_desktop.forget_all()
        if k.startswith("kiosk_"):
            try:
                kiosk.check_settings(k, v)
            except ValueError as e:
                _err(e)
        if k == "winget_release_mode" and v not in ("off", "days", "manual"):
            _err("Freigabe neuer winget-Versionen: off, days oder manual.")
        if k == "toast_language" and v not in ("de", "en"):
            _err("Sprache der Benachrichtigung: de oder en.")
        if k == "reboot_sender":
            v = rebootmsg_clean(v, 60)
        if k.startswith("reboot_msg_"):
            v = rebootmsg_clean(v, 400)
        if k == "wol_relays":
            # 2.31: fixed relays - computer names, separated by comma or line break
            names = [x.strip() for x in re.split(r"[,;\s]+", str(v or "")) if x.strip()]
            if any(not re.match(r"^[A-Za-z0-9._-]{1,253}$", x) for x in names) or len(names) > 50:
                _err("Feste Relays: Computernamen, durch Komma getrennt (höchstens 50).")
            v = ", ".join(dict.fromkeys(names))
        if k == "inuse_background":
            try:
                v = inuse.clean_background(v)   # 2.68.11: background helpers that do not count as "open"
            except ValueError as e:
                _err(e)
        if k == "inuse_exempt":
            try:
                v = inuse.clean_exempt(v)   # 2.56.0: winget IDs/patterns that may update while open
            except ValueError as e:
                _err(e)
        if k == "label_footer":
            v = labels.clean_footer(v)
        if k == "label_size":
            try:
                v = labels.clean_size(v)   # 2.62.0: one size for all labels
            except ValueError as e:
                _err(e)
        if k == "toast_sender":
            v = re.sub(r"[\x00-\x1f<>]", "", str(v or "")).strip()[:60]
        if k in ("repo_upload_types", "repo_edit_types"):
            # 2.27: ADDITIONAL file types (2.63.3: the standard types are fixed) - extensions without a dot, separated by comma
            parts = [x.strip().lower().lstrip(".") for x in re.split(r"[,;\s]+", str(v or "")) if x.strip()]
            if any(not re.match(r"^[a-z0-9]{1,12}$", x) for x in parts) or len(parts) > 200:
                _err("Dateitypen: Endungen wie msi, exe, zip – durch Komma getrennt.")
            fixed = set(repofiles.UPLOAD_TYPES) if k == "repo_upload_types" else repoedit.TEXT_EXT
            v = ",".join(x for x in dict.fromkeys(parts) if x not in fixed)
        if k == "dns_servers":
            v = ", ".join(x.strip() for x in str(v or "").replace(";", ",").split(",") if x.strip())
            if len(v) > 500 or any(not re.match(r"^[A-Za-z0-9.\-:]+$", x) for x in v.split(", ") if x):
                _err("DNS-Server: Namen oder IP-Adressen, durch Komma getrennt.")
        if k in ("dns_cache_minutes", "dns_direct", "dns_servers"):
            from . import dnsres
            dnsres.flush()  # apply new rules immediately
        if k == "ad_filter" and not (str(v).startswith("(") and str(v).endswith(")")):
            _err("LDAP-Filter muss in Klammern stehen.")
        if k == "repo_path" and str(v or "").strip():
            pth = str(v).strip()
            if not (pth.startswith("\\\\") or pth.startswith("//")):
                norm = os.path.normpath(pth)
                if not (norm == "/repo" or norm.startswith("/repo/")):
                    _err("Repository: UNC-Pfad (\\\\server\\freigabe) oder ein Ordner unter /repo (PK_REPO_MOUNT) angeben.")
        if k == "ldap_cert_strict" and not v and db.setting("ldap_cert_strict"):
            if ad.security(data.get("ldap_security") or None) == "sasl":
                pklog.warn("system", "Strikte Prüfung ausgeschaltet – ohne Zertifikat wird jetzt NTLM verwendet, wenn Kerberos "
                                     "nicht klappt.", user=user["username"])
            else:
                pklog.warn("system", "Strikte Prüfung des LDAPS-Zertifikats ausgeschaltet – ein geändertes Zertifikat wird dann "
                                     "ohne Bestätigung übernommen (Kennwörter gingen an jeden, der sich als DC ausgibt). "
                                     "Empfohlen: PK_LDAP_CA_FILE (CA der Domäne).", user=user["username"])
        if k == "ldap_security":
            v = str(v or "").strip().lower()
            if v and v not in ad.SECURITY_MODES:
                _err("Unbekannte Verbindungsart zum AD.")
        if k == "auth_mode":
            v = str(v or "").strip().lower()
            if v and v not in kerberos.MODES:
                _err("Unbekanntes Anmeldeverfahren.")
            if v == "kerberos" and not kerberos.available()[0]:
                _err("Die Kerberos-Bibliotheken fehlen im Container – Image neu bauen (docker compose build).")
        if str(db.setting(k)) != str(v):
            if k == "winget_release_mode":
                from . import wingetrelease
                wingetrelease.freeze(v)  # 2.36.2: previously approved versions stay approved
            db.set_setting(k, v)
            changed.append(k)
    if "ldap_security" in changed:
        pklog.warn("system", f"Verbindung zum AD: {ad.SECURITY_LABELS[ad.security()]}", user=user["username"])
    if "auth_mode" in changed:
        _reset_connections()  # discard existing SMB sessions using the old method
        pklog.info("system", f"Anmeldeverfahren für WinRM/SMB: {kerberos.MODE_LABELS.get(kerberos.mode(), kerberos.mode())}",
                   user=user["username"])
    if changed:
        pklog.info("system", "Einstellungen geändert: " + ", ".join(changed), user=user["username"])
    return {"changed": changed}


@app.get("/api/system")
def api_system(user=U):
    from . import diagnostics
    hist = diagnostics.history()
    return {
        "version": config.VERSION, "version_since": hist[-1]["started_at"] if hist else None,
        "domain": config.DOMAIN, "netbios": config.NETBIOS, "ldap_servers": config.LDAP_SERVERS,
        "ldap_port": ad.port(), "ldap_security": ad.security(), "ldap_security_env": ad.security(config.LDAP_SECURITY),
        "ldap_security_set": db.setting_raw("ldap_security") or "", "ldap_sasl": ad.sasl_state(),
        "ldap_security_modes": [{"key": k, "label": v} for k, v in ad.SECURITY_LABELS.items()],
        "base_dn": config.BASE_DN, "computer_base_dns": config.COMPUTER_BASE_DNS,
        "access_group": config.ACCESS_GROUP, "service_user": config.service_login(),
        "ldap_configured": config.ldap_configured(), "ldap_fingerprint": db.setting("ldap_cert_fingerprint"),
        "ldap_fingerprints": ad._fingerprints(), "ldap_pending": json.loads(db.setting_raw("ldap_cert_pending") or "{}"),
        "ldap_strict": bool(db.setting("ldap_cert_strict")), "ldap_ca": bool(ad.CA_FILE),
        "winrm": {"auth": kerberos.mode(), "env_auth": config.WINRM_AUTH, "set_mode": db.setting_raw("auth_mode") or "", "https": config.WINRM_HTTPS, "port": config.WINRM_PORT},
        "kerberos": {"available": kerberos.available()[0], "version": kerberos.available()[1] if kerberos.available()[0] else "",
                     "realm": kerberos.realm(), "conf": kerberos.conf_path(), "kdc": kerberos.KDC_ENV,
                     "principal": kerberos.principal(config.service_user()) if config.service_user() else "",
                     "modes": [{"key": k, "label": v} for k, v in kerberos.MODE_LABELS.items()]},
        "repo_user": config.repo_login(), "data_dir": config.DATA_DIR,
        "db_size": os.path.getsize(config.DB_PATH) if os.path.exists(config.DB_PATH) else 0,
        "db": db.stats(), "db_maintenance_last": db.setting_raw("db_maintenance_last"),
        "scheduler": scheduler.state, "background": scheduler.running(), "winget": winget.status(),
        "scanning": len(inventory.scanning_ids()),
        "guard": guard.status(),
        "load": loadstats.view(),
    }


# --- Backups ---------------------------------------------------------------------------
@app.get("/api/backups")
def api_backups(user=U):
    try:
        d = backup.directory()
        free = shutil.disk_usage(d).free
    except OSError as e:
        return {"dir": None, "error": str(e), "items": []}
    return {"dir": d, "free": free, "same_disk": backup.on_data_disk(d), "items": backup.listing(),
            "last": db.setting_raw("backup_last")}


@app.post("/api/backups")
def api_backup_create(user=U):
    try:
        return backup.create(user=user["username"])
    except (OSError, sqlite3.Error) as e:
        _err(f"Sicherung fehlgeschlagen: {e}")


@app.get("/api/backups/{name}")
def api_backup_download(name: str, user=U):
    try:
        p = backup.path_of(name)
    except ValueError as e:
        raise HTTPException(404, str(e))
    # For download without key files: keep the database and key separate (otherwise the
    # encrypted passwords could be decrypted with the download). The full backup stays in the backup folder.
    tmp = backup.download_copy(p)
    pklog.warn("system", f"Sicherung heruntergeladen (ohne Schlüssel): {name}", user=user["username"])
    return FileResponse(tmp, media_type="application/zip", filename=name.replace(".zip", "-ohne-schluessel.zip"),
                        background=BackgroundTask(os.remove, tmp))


@app.delete("/api/backups/{name}")
def api_backup_delete(name: str, user=U):
    try:
        backup.delete(name, user=user["username"])
    except (ValueError, OSError) as e:
        _err(e)
    return {"ok": True}


@app.post("/api/system/guard/reset")
def api_guard_reset(user=U):
    guard.reset(user["username"])
    ok = guard.verify_account()
    return {"ok": ok, "guard": guard.status()}


@app.post("/api/system/run/{key}")
def api_system_run(key: str, user=U):
    if key not in ("ad", "heartbeat", "winget", "rematch", "dbmaint"):
        _err("Unbekannte Aufgabe")
    scheduler.run_now(key, user["username"])
    pklog.info("system", f"Aufgabe '{key}' manuell gestartet.", user=user["username"])
    return {"ok": True}


@app.post("/api/system/ldaptest")
def api_ldaptest(user=U):
    try:
        c = ad.service_conn()
        c.unbind()
        return {"ok": True, "fingerprint": db.setting("ldap_cert_fingerprint"), "security": ad.security(),
                "mech": ad.sasl_state()["mech"] if ad.security() == "sasl" else ""}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# --- Active Directory: containers, reconciliation, AD collections ------------------------------------
AD_KEYS = ["ad_auto_sync", "ad_sync_minutes", "ad_remove_missing", "ad_sync_disabled", "ad_ou_collections",
           "ad_group_collections"]


@app.get("/api/ad/settings")
def api_ad_settings(user=U):
    out = {k: db.setting(k) for k in AD_KEYS}
    out.update({"rules": ad.container_rules(), "last_sync": db.setting("ad_last_sync"),
                "last_status": db.setting("ad_last_status"), "base_dn": config.BASE_DN, "domain": config.DOMAIN,
                "rules_paths": {r["dn"]: ad.dn_path(r["dn"]) for r in ad.container_rules()}})
    return out


@app.put("/api/ad/settings")
def api_ad_settings_save(data: dict = Body(...), user=U):
    for k in AD_KEYS:
        if k in data:
            v = int(float(data[k] or 0))
            if k == "ad_sync_minutes" and not 5 <= v <= 100000:
                _err("Abgleich-Intervall: mindestens 5 Minuten.")
            db.set_setting(k, v)
    if "rules" in data:
        rules = []
        for r in data["rules"] or []:
            dn = (r.get("dn") or "").strip()
            if not dn or not ad._is_under(dn, config.BASE_DN):
                _err(f"Container liegt nicht in der Domäne: {dn}")
            if dn.lower() not in {x["dn"].lower() for x in rules}:
                rules.append({"dn": dn, "include": bool(r.get("include", True))})
        if not any(r["include"] for r in rules):
            _err("Mindestens ein Container muss eingeschlossen sein.")
        db.set_setting("ad_containers", json.dumps(rules, ensure_ascii=False))
    pklog.info("ad", "AD-Abgleich-Einstellungen geändert.", user=user["username"])
    if "ad_ou_collections" in data or "ad_group_collections" in data:
        try:
            ad.sync_ad_collections()
        except Exception as e:
            pklog.warn("ad", f"AD-Sammlungen: {e}")
    return api_ad_settings(user)


@app.get("/api/ad/browse")
def api_ad_browse(dn: str = "", groups: int = 0, user=U):
    """Tree selection: one level of AD (OUs/containers and optionally groups)."""
    try:
        return ad.browse(dn or None, bool(groups))
    except ad.ADError as e:
        _err(e)
    except Exception as e:
        _err(f"AD nicht erreichbar: {e}")


@app.get("/api/ad/groups")
def api_ad_groups(q: str = "", user=U):
    try:
        return ad.search_groups(q)
    except ad.ADError as e:
        _err(e)
    except Exception as e:
        _err(f"AD nicht erreichbar: {e}")


@app.get("/api/ad/containers")
def api_ad_containers(user=U):
    try:
        return ad.list_containers()
    except ad.ADError as e:
        _err(e)


# --- Service account / repository account (maintained in the UI) ------------------------------
def _accounts():
    from . import vault  # noqa: F401
    svc_ui = bool(db.setting_raw("svc_user"))
    repo_ui = bool(db.setting_raw("repo_user"))
    return {
        "service": {"user": config.service_user(), "login": config.service_login(), "source": config.service_source(),
                    "password_set": bool(config.service_password())},
        "repo": {"user": config.repo_user() if (repo_ui or config.ENV_REPO_USER) else "", "login": config.repo_login(),
                 "source": "ui" if repo_ui else ("env" if config.ENV_REPO_USER else "service"),
                 "password_set": bool(config.repo_password())},
        "env_service": bool(config.ENV_SERVICE_USER), "env_repo": bool(config.ENV_REPO_USER), "ui_service": svc_ui,
    }


def _reset_connections():
    try:
        import smbclient
        smbclient.reset_connection_cache()
    except Exception:
        pass
    guard.reset(None)


@app.post("/api/system/ldap/trust")
def api_ldap_trust(user=U):
    p = ad.trust_pending()
    if not p:
        _err("Kein geändertes Zertifikat zur Bestätigung vorhanden.")
    pklog.warn("ldap", f"Neues LDAPS-Zertifikat von {p['host']} bestätigt: {p['fingerprint']}", user=user["username"])
    return {"ok": True, **p}


@app.post("/api/system/kerberos/test")
def api_kerberos_test(data: dict = Body(default={}), user=U):
    c = None
    if data.get("computer_id"):
        c = db.q1("SELECT * FROM computers WHERE id=?", (int(data["computer_id"]),))
        if not c:
            raise HTTPException(404, "Computer nicht gefunden")
    m = data.get("mode") if data.get("mode") in kerberos.MODES else "kerberos"
    res = kerberos.test(c, m)
    pklog.info("system", f"Kerberos-Test ({m}){' mit ' + c['name'] if c else ''}: "
                         + ("erfolgreich" if res["ok"] else "fehlgeschlagen – " + next((s["step"] for s in res["steps"] if not s["ok"]), "")),
               user=user["username"])
    return res


@app.get("/api/system/accounts")
def api_accounts(user=U):
    return _accounts()


@app.put("/api/system/accounts")
def api_accounts_save(data: dict = Body(...), user=U):
    """Saves the service and/or repository account. The service account is checked via LDAP first,
    so that a wrong password does not lead to an account lockout through automatic accesses."""
    from . import vault
    which = data.get("which")
    if which not in ("service", "repo"):
        _err("Unbekanntes Konto")
    name = (data.get("user") or "").strip()
    pw = data.get("password")
    if data.get("reset"):
        db.ex("DELETE FROM settings WHERE key IN (?, ?)", ("svc_user", "svc_password") if which == "service"
              else ("repo_user", "repo_password"))
        _reset_connections()
        pklog.info("system", f"{'Dienstkonto' if which == 'service' else 'Repository-Konto'} zurückgesetzt "
                             f"(es gilt wieder die .env bzw. das Dienstkonto).", user=user["username"])
        return _accounts()
    if not name or any(ch in name for ch in "\r\n\t\"'<>"):
        _err("Benutzername fehlt oder ist ungültig.")
    key_u, key_p = ("svc_user", "svc_password") if which == "service" else ("repo_user", "repo_password")
    if not pw:
        # Only the name changes - keep the existing password (only if already maintained in the UI)
        if not db.setting_raw(key_u):
            _err("Bitte das Kennwort angeben.")
        pw = vault.decrypt(db.setting_raw(key_p))
    if which == "service" and not data.get("skip_test"):
        upn = config._qualify(name, prefer_upn=True)
        res = {}
        try:
            c = ad.bind(upn, pw, res)
        except ad.ADError as e:
            _err(f"{ad.label()} nicht erreichbar, Konto nicht geprüft: {e}")
        if c is None:
            text, _acc = guard.explain(f"{res.get('description', '')} {res.get('message', '')}")
            _err("Anmeldung mit diesem Konto abgelehnt – nicht gespeichert. " + (text or "Benutzer/Kennwort prüfen."))
        c.unbind()
    db.set_setting(key_u, name)
    db.set_setting(key_p, vault.encrypt(pw))
    _reset_connections()
    pklog.info("system", f"{'Dienstkonto' if which == 'service' else 'Repository-Konto'} auf '{name}' gesetzt.",
               user=user["username"])
    return _accounts()


@app.get("/api/system/diagnostics")
def api_diagnostics(days: int = 7, anon: int = 1, user=U):
    """Download the diagnostics package as a ZIP (is never sent automatically)."""
    from . import diagnostics
    data, name = diagnostics.build(days, bool(anon), user=user["username"])
    return Response(data, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{name}"',
                                                                 "Cache-Control": "no-store"})


@app.get("/api/system/pscheck")
def api_pscheck(user=U):
    """2.54.0: check mode "PowerShell-Protokoll" - state, calls per function, findings, Prüflauf."""
    from . import pscheck
    return pscheck.summary()


@app.put("/api/system/pscheck")
def api_pscheck_set(data: dict = Body(...), user=U):
    from . import pscheck
    pscheck.set_enabled(bool(data.get("enabled")), user=user["username"])
    return pscheck.summary()


@app.delete("/api/system/pscheck")
def api_pscheck_clear(user=U):
    from . import pscheck
    pscheck.clear(user=user["username"])
    return pscheck.summary()


@app.post("/api/system/pscheck/run")
def api_pscheck_run(data: dict = Body(...), user=U):
    from . import pscheck
    try:
        return pscheck.start_run(int(data.get("cid") or 0), user=user["username"])
    except ValueError as e:
        _err(e)


@app.get("/api/system/pscheck/report")
def api_pscheck_report(anon: int = 1, user=U):
    from . import pscheck
    return PlainTextResponse(pscheck.report(bool(anon)), media_type="text/plain; charset=utf-8",
                             headers={"Cache-Control": "no-store"})


@app.get("/api/system/diagnostics/lookup")
def api_diagnostics_lookup(alias: str, user=U):
    from . import diagnostics
    if not alias or len(alias) > 100:
        _err("Platzhalter angeben, z. B. PC-017.")
    return {"items": diagnostics.lookup(alias)}


@app.get("/api/system/diagnostics/mapping")
def api_diagnostics_mapping(user=U):
    """Mapping placeholder -> real names (stays with you - do not send along)."""
    from . import diagnostics
    pklog.info("system", "Zuordnung der Diagnose-Platzhalter heruntergeladen.", user=user["username"])
    return PlainTextResponse(diagnostics.mapping_csv(), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": 'attachment; filename="pocketknife-diagnose-zuordnung.csv"',
                                      "Cache-Control": "no-store"})


@app.post("/api/system/toast/test")
def api_toast_test(data: dict = Body(...), user=U):
    """Test notification to the logged-on users of a known computer."""
    from . import toast
    name = str(data.get("host") or "").strip().lower()
    c = db.q1("SELECT * FROM computers WHERE lower(name)=? OR lower(dns_name)=?", (name, name)) if name else None
    if not c:
        _err("Computer nicht gefunden – Namen aus der Computerliste angeben.")
    try:
        return toast.test(c, user["username"])
    except Exception as e:  # noqa: BLE001
        _err(f"Nicht gesendet: {e}")


@app.get("/api/system/proxy")
def api_proxy_get(user=U):
    from . import proxy
    return proxy.settings()


@app.get("/api/updstatus")
def api_updstatus(user=U):
    """2.40: settings and state of the update status (Windows/Office)."""
    from . import updstatus
    counts = {r["s"] or "unbekannt": r["n"] for r in db.q("SELECT win_update s, COUNT(*) n FROM computers GROUP BY win_update")}
    ocounts = {r["s"] or "unbekannt": r["n"] for r in db.q("SELECT office_update s, COUNT(*) n FROM computers GROUP BY office_update")}
    refs = db.q("SELECT kind, key, MAX(CAST(value AS INTEGER)) top, COUNT(*) n, MAX(source) src FROM update_refs WHERE kind='win' "
                "GROUP BY kind, key ORDER BY CAST(key AS INTEGER) DESC LIMIT 20")
    return {"grace_days": db.setting("update_grace_days"), "msrc": bool(db.setting("update_msrc")), "tree": bool(db.setting("update_tree")),
            "at": db.val("SELECT value FROM settings WHERE key='update_status_at'"), "msrc_builds": db.val("SELECT value FROM settings WHERE key='update_status_msrc'"),
            "office_channels": db.val("SELECT value FROM settings WHERE key='update_status_office'"),
            "windows": counts, "office": ocounts, "builds": refs, "running": updstatus._lock.locked()}


@app.put("/api/updstatus")
def api_updstatus_save(data: dict = Body(...), user=U):
    try:
        days = int(str(data.get("grace_days", "")))
    except (TypeError, ValueError):
        _err("Karenzzeit in Tagen angeben (0–60).")
    if not 0 <= days <= 60:
        _err("Karenzzeit in Tagen angeben (0–60).")
    for k, v in (("update_grace_days", str(days)), ("update_msrc", "1" if data.get("msrc") else "0"),
                 ("update_tree", "1" if data.get("tree") else "0")):
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (k, v))
    pklog.info("system", f"Update-Status: Karenzzeit {days} Tage, Microsoft-Abgleich {'an' if data.get('msrc') else 'aus'}, "
                         f"fertige Sammlungen {'an' if data.get('tree') else 'aus'}.", user=user["username"])
    return {"ok": True}


@app.post("/api/updstatus/refresh")
def api_updstatus_refresh(user=U):
    from . import updstatus
    if updstatus._lock.locked():
        return {"running": True}
    threading.Thread(target=lambda: updstatus.refresh(user["username"]), name="updstatus", daemon=True).start()
    return {"started": True}


# --- 2.68.20: data protection - record of processing activities (Art. 30 GDPR) -------------------------------
@app.get("/api/privacy")
def api_privacy(user=U):
    from . import privacy
    return {"record": privacy.load(), "facts": privacy.facts()}


@app.put("/api/privacy")
def api_privacy_save(data: dict = Body(...), user=U):
    from . import privacy
    try:
        r = privacy.save(data, user)
    except ValueError as e:
        _err(e)
    pklog.info("system", "Datenschutz: Verzeichnis der Verarbeitungstätigkeiten gespeichert.", user=user["username"])
    return {"record": r}


@app.get("/api/settings/pkg-run-as")
def api_pkg_run_as(user=U):
    """2.39: account for packages ("Wie in den Einstellungen") and what the warning has to mention."""
    n_build = db.val("SELECT COUNT(*) FROM tenants WHERE allow_packages=1", default=0)
    return {"value": db.setting("pkg_run_as"), "options": steps.PKG_RUN_AS_SETTING,
            "service_login": config.service_login(), "service_password": bool(config.service_password()),
            "tenants_build": n_build}


@app.put("/api/settings/pkg-run-as")
def api_pkg_run_as_save(data: dict = Body(...), user=U):
    v = data.get("value")
    if v not in steps.PKG_RUN_AS_SETTING:
        _err("Pakete ausführen als: system oder deploy.")
    old = db.setting("pkg_run_as")
    if v == old:
        return {"value": v, "changed": False}
    if v == "deploy":
        if not data.get("confirm"):
            _err("Bitte den Sicherheitshinweis bestätigen.")
        if not config.service_password():
            _err("Für das Dienstkonto ist kein Kennwort hinterlegt (Einstellungen → Verbindung & Konten).")
    db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('pkg_run_as', ?)", (v,))
    if v == "deploy":
        pklog.warn("system", f"Pakete laufen jetzt als Dienstkonto ({config.service_login() or '?'}) – während jedes "
                   "Schritts liegt dessen Kennwort in einer geplanten Aufgabe auf dem Zielcomputer. Empfohlen ist "
                   "„Lokales System“.", user=user["username"])
    else:
        pklog.info("system", "Pakete laufen jetzt als Lokales System.", user=user["username"])
    return {"value": v, "changed": True}


@app.put("/api/system/proxy")
def api_proxy_save(data: dict = Body(...), user=U):
    from . import proxy
    try:
        r = proxy.save(data)
    except ValueError as e:
        _err(e)
    pklog.info("system", f"Proxyserver gespeichert: {r['url'] or '–'} (Anmeldung: {r['user'] or 'keine'}, "
               f"Clients: {'ja' if r['clients'] else 'nein'}).", user=user["username"])
    return r


@app.post("/api/system/proxy/test")
def api_proxy_test(user=U):
    """Downloads the first bytes of the winget catalog - through the configured proxy (or directly if none is configured)."""
    from . import proxy, winget
    return proxy.test(winget.URLS[0]) | {"url": winget.URLS[0]}


@app.get("/api/system/dns")
def api_dns_status(user=U):
    from . import dnsres
    return dnsres.status()


@app.post("/api/system/dns/flush")
def api_dns_flush(user=U):
    """\"DNS-Cache leeren\": discard stored name resolutions - the next heartbeat asks anew."""
    from . import dnsres
    n = dnsres.flush()
    pklog.info("system", f"DNS-Zwischenspeicher geleert ({n} Einträge).", user=user["username"])
    return {"flushed": n}


@app.post("/api/system/dns/test")
def api_dns_test(data: dict = Body(...), user=U):
    """Resolve a name (using the configured method, without cache) - for checking the settings."""
    from . import dnsres
    name = str(data.get("name") or "").strip()
    if not name or len(name) > 255 or not re.match(r"^[A-Za-z0-9.\-]+$", name):
        _err("Bitte einen Rechnernamen angeben.")
    t0 = time.time()
    ip = dnsres.resolve(name, fresh=True)
    sysip = dnsres._resolve_system(name)
    return {"name": name, "ip": ip, "system_ip": sysip, "ms": int((time.time() - t0) * 1000),
            "direct": bool(db.setting("dns_direct")), "servers": dnsres.servers() if db.setting("dns_direct") else []}


@app.post("/api/system/hosttest")
def api_hosttest(data: dict = Body(...), user=U):
    host = (data.get("host") or "").strip()
    if not host or any(ch in host for ch in " \\/'\"`;"):
        _err("Ungültiger Hostname")
    # The service account logs on here - only at known computers or names of the own domain,
    # not at arbitrary addresses (otherwise the logon could be redirected to a foreign server)
    h = host.lower()
    known = db.q1("SELECT 1 FROM computers WHERE lower(name)=? OR lower(dns_name)=? OR ip_addresses LIKE ? ESCAPE '\\'",
                  (h, h, util.like_pattern(host)))
    dom = (config.DOMAIN or "").lower()
    if not known and not ("." not in h and not h.replace(".", "").isdigit()) and not (dom and h.endswith("." + dom)):
        _err(f"Nur Computer aus der Liste oder Namen der Domäne {config.DOMAIN or ''} – keine fremden Adressen.")
    return remote.test_connection(host)


# --- Software kiosk -------------------------------------------------------------------------
def _ip(request):
    return request.client.host if request.client else "?"


def _kerr(fn, *a):
    try:
        return fn(*a)
    except ValueError as e:
        _err(e)


@app.get("/api/kiosk/info")
def api_kiosk_info():
    """For the login page of the kiosk (without login): enabled? Title."""
    on = sso.enabled()
    return {"enabled": kiosk.enabled(), "title": db.setting("kiosk_title") or "Software-Kiosk", "app": config.APP_NAME,
            "sso": on, "sso_hosts": sso.hosts() if on else []}


@app.post("/api/kiosk/sso")
def api_kiosk_sso(request: Request):
    """Logon with Windows (Kerberos/SPNEGO). Without a ticket: 401 with "WWW-Authenticate: Negotiate" - the browser
    then requests a ticket from the DC and repeats the request. Error afterwards: 403 (without a new challenge, so that
    the browser does not loop or show a login window)."""
    if not sso.enabled():
        return JSONResponse({"detail": "Die Windows-Anmeldung ist nicht eingeschaltet."}, status_code=404)
    hdr = request.headers.get("authorization") or ""
    if not hdr.lower().startswith("negotiate "):
        return JSONResponse({"detail": "Windows-Anmeldung: Der Browser hat kein Kerberos-Ticket geschickt."},
                            status_code=401, headers={"WWW-Authenticate": "Negotiate", "Cache-Control": "no-store"})
    try:
        token, info, out = auth.login_sso(hdr, _ip(request))
    except sso.SSOError as e:
        return JSONResponse({"detail": str(e)}, status_code=403, headers={"Cache-Control": "no-store"})
    resp = JSONResponse({k: info[k] for k in ("username", "display_name", "role")}, headers={"Cache-Control": "no-store"})
    if out:
        resp.headers["WWW-Authenticate"] = "Negotiate " + base64.b64encode(out).decode("ascii")
    resp.set_cookie(auth.COOKIE, token, httponly=True, secure=config.SECURE_COOKIE, samesite="strict",
                    max_age=config.SESSION_HOURS * 3600, path="/")
    return resp


@app.get("/api/kiosk/me")
def api_kiosk_me(request: Request, user=K):
    comps, hint = kiosk.computers_for(user["username"], _ip(request))
    return {"username": user["username"], "display_name": user["display_name"], "role": user.get("role"),
            "computers": comps, "hint": hint, "idle_minutes": auth.idle_minutes(), "enabled": kiosk.enabled(),
            "title": db.setting("kiosk_title") or "Software-Kiosk", "version": config.VERSION}


@app.get("/api/kiosk/catalog")
def api_kiosk_catalog(request: Request, computer_id: int, user=K):
    if not kiosk.enabled():
        _err("Der Software-Kiosk ist ausgeschaltet.")
    _kerr(kiosk.check_computer, user["username"], _ip(request), computer_id)
    return {"items": kiosk.catalog(computer_id, user["username"]), "reboot": kiosk.reboot_info(computer_id)}


@app.post("/api/kiosk/request")
def api_kiosk_request(request: Request, data: dict = Body(...), user=K):
    try:
        cid, pid = int(data.get("computer_id")), int(data.get("package_id"))
    except (TypeError, ValueError):
        _err("Ungültige Anfrage.")
    return _kerr(kiosk.request, user, _ip(request), cid, pid, data.get("action") or "install")


@app.post("/api/kiosk/requests/{rid}/withdraw")
def api_kiosk_withdraw(rid: int, user=K):
    return {"ok": _kerr(kiosk.withdraw, user, rid)}


@app.get("/api/kiosk/requests")
def api_kiosk_requests(user=K):
    return kiosk.my_requests(user["username"])


@app.post("/api/kiosk/reboot")
def api_kiosk_reboot(request: Request, data: dict = Body(...), user=K):
    try:
        cid = int(data.get("computer_id"))
    except (TypeError, ValueError):
        _err("Ungültige Anfrage.")
    return _kerr(kiosk.plan_reboot, user, _ip(request), cid, str(data.get("when") or ""))


# Kiosk administration (admins only)
@app.get("/api/kiosk/admin")
def api_kiosk_admin(user=U):
    covered = deploy.covered_cache_packages()  # 2.66.1
    return {"items": kiosk.admin_items(), "requests": kiosk.admin_requests(),
            "packages": [{"id": r["id"], "name": r["name"], "version": r["version"], "cache": bool(r["cache"]), "covered": r["id"] in covered}
                         for r in db.q("SELECT id, name, version, id IN (SELECT package_id FROM winget_cache WHERE package_id IS NOT NULL) cache "
                                       "FROM packages ORDER BY name COLLATE NOCASE")],
            "collections": _collection_choices(user), "enabled": kiosk.enabled(),
            "settings": {k: db.setting(k) for k in db.DEFAULT_SETTINGS if k.startswith("kiosk_")},
            "url": (mailer.base_url() or "").rstrip("/") + "/kiosk", "sso": sso.info()}


@app.put("/api/kiosk/admin/items/{pid}")
def api_kiosk_item_save(pid: int, data: dict = Body(...), user=U):
    _kerr(kiosk.save_item, pid, data)
    pklog.info("kiosk", f"Kiosk-Eintrag für Paket #{pid} gespeichert.", user=user["username"])
    return {"ok": True}


@app.get("/api/kiosk/icon/{pid}")
def api_kiosk_icon(pid: int, user=K):
    data, typ = kiosk.get_icon(pid)
    if not data:
        raise HTTPException(404)
    return Response(content=bytes(data), media_type=typ,
                    headers={"Cache-Control": "private, max-age=604800", "Content-Security-Policy": "default-src 'none'"})


@app.put("/api/kiosk/admin/items/{pid}/icon")
async def api_kiosk_icon_set(pid: int, request: Request, user=U):
    data = await request.body()
    try:
        kiosk.set_icon(pid, data)
    except ValueError as e:
        _err(e)
    pklog.info("kiosk", f"Symbol für Paket #{pid} hinterlegt.", user=user["username"])
    return {"ok": True}


@app.put("/api/kiosk/admin/sso/keytab")
async def api_kiosk_keytab_set(request: Request, user=U):
    data = await request.body()
    try:
        return sso.save_keytab(data, user=user["username"])
    except sso.SSOError as e:
        _err(e)


@app.delete("/api/kiosk/admin/sso/keytab")
def api_kiosk_keytab_clear(user=U):
    sso.clear_keytab(user=user["username"])
    return sso.info()


@app.post("/api/kiosk/admin/sso/test")
def api_kiosk_sso_test(user=U):
    return {"steps": sso.test(), "info": sso.info()}


@app.delete("/api/kiosk/admin/items/{pid}/icon")
def api_kiosk_icon_clear(pid: int, user=U):
    kiosk.clear_icon(pid)
    return {"ok": True}


@app.delete("/api/kiosk/admin/items/{pid}")
def api_kiosk_item_delete(pid: int, user=U):
    db.ex("DELETE FROM kiosk_items WHERE package_id=?", (pid,))
    pklog.info("kiosk", f"Paket #{pid} aus dem Kiosk entfernt.", user=user["username"])
    return {"ok": True}


@app.post("/api/kiosk/admin/requests/{rid}/{what}")
def api_kiosk_decide(rid: int, what: str, data: dict = Body(default={}), user=U):
    if what not in ("approve", "reject"):
        raise HTTPException(404)
    return _kerr(kiosk.decide, rid, what == "approve", user["username"], data.get("note") or "")


# --- User interface ------------------------------------------------------------------------------
class _Static(StaticFiles):
    """Audit 2026-11 (ZAP "Directory Browsing"): "/static/app.js/" delivered the file again - a path with a trailing
    slash is never a file here, and there are no directory listings: 404."""

    async def get_response(self, path, scope):
        if str(scope.get("path") or "").endswith("/"):
            from starlette.exceptions import HTTPException as _StarletteHTTPException
            raise _StarletteHTTPException(status_code=404)
        return await super().get_response(path, scope)


app.mount("/static", _Static(directory=config.STATIC_DIR), name="static")


_PAGES = {}


def _page(name):
    """HTML page with a version suffix on scripts and stylesheets (.../app.js?v=2.23.4): after an update every
    browser is guaranteed to load the new UI - even if it still has the old file in its cache."""
    html = _PAGES.get(name)
    if html is None:
        with open(os.path.join(config.STATIC_DIR, name), encoding="utf-8") as fh:
            html = re.sub(r'((?:src|href)="/static/[^"?]+\.(?:js|css))"',
                          lambda m: f'{m.group(1)}?v={urllib.parse.quote(config.VERSION)}"', fh.read())
        _PAGES[name] = html
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@app.get("/")
def index():
    return _page("index.html")


@app.get("/kiosk")
def kiosk_page():
    """Software kiosk for users (own, simple page)."""
    return _page("kiosk.html")


@app.get("/remote")
def remote_page():
    """Remote session (RDP/VNC) in its own browser tab."""
    return _page("remote.html")


@app.get("/favicon.ico")
def favicon():
    return FileResponse(os.path.join(config.STATIC_DIR, "logo.svg"), media_type="image/svg+xml")
